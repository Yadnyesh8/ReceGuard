"""Pass 3: def-use linking within a handler scope.

Taint propagates through direct assignment, attribute access on a tainted
object, tuple unpacking from a tainted call, and membership in a list or dict
that is later iterated.

Calls into project code are followed (see ``analyze_handler`` and
``project.py``): the helper's body is walked by the same visitor, so its reads,
decisions and writes join the handler's graph, ordered at the call that reached
them. Anything found across a call is reported at medium confidence.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import libcst as cst
from libcst.metadata import PositionProvider

from .matchers import (
    GUARD_RETRY_WRAPPER,
    Role,
    Site,
    classify_call,
    collect_calls,
    column_names,
    dotted,
    string_literal,
)

if TYPE_CHECKING:
    from .project import ClassRef, Helper, ProjectIndex, Target

# How far a call chain is followed out of the handler. Three covers
# route -> service -> repository; past that the taint links are too loose to
# trust and the finding would be noise.
MAX_HOPS = 3

# Names whose call almost always ends the transaction; used for ordering checks.
_COMMIT_METHODS = frozenset({"commit", "flush"})

# Exception names that mean "PostgreSQL asked you to retry".
_RETRYABLE = frozenset(
    {
        "SerializationFailure",
        "DeadlockDetected",
        "OperationalError",
        "DBAPIError",
        "IntegrityError",
        "TransactionRollbackError",
    }
)
_RETRYABLE_CODES = frozenset({"40001", "40P01", "23505", "23P01"})


@dataclass
class Taint:
    """A local name carrying a value that came out of the database."""

    name: str
    origin: Site
    attributes: set[str] = field(default_factory=set)


@dataclass
class Decision:
    node: cst.CSTNode
    line: int
    end_line: int
    tainted_names: set[str]
    columns: list[str]
    kind: str  # "if" | "assert" | "boolop" | "compare" | "ternary"
    is_threshold: bool  # a comparison against something, not just a None check
    is_existence: bool  # `if x is None` / `if not x` -> create-if-absent shape
    seq: tuple = ()
    # Which way an existence test points, and the shape of its `if`. Telling
    # "fail unless it exists" from "fail if it already exists" needs both.
    absent_when_true: bool | None = None
    body_lines: tuple[int, int] | None = None
    else_lines: tuple[int, int] | None = None
    body_exits: bool = False

    def row_absent_at(self, write_seq: tuple) -> bool:
        """Can the row this test looked for be missing when the write runs?

        ``if user is None: raise`` guarantees it exists from there on, which is
        an ordinary load of a parent row. ``if existing: raise`` guarantees it
        does not, which is create-if-absent. Anything unclear answers True.
        """
        if self.absent_when_true is None:
            return True
        # The write's line in the function this test lives in: its own line when
        # they share a function, the line of the call that reached it otherwise.
        frame = len(self.seq) - 2
        line = -1
        if frame >= 0 and len(write_seq) >= frame + 2 and write_seq[:frame] == self.seq[:frame]:
            line = write_seq[frame]
        if self.body_lines and self.body_lines[0] <= line <= self.body_lines[1]:
            return self.absent_when_true
        if self.else_lines and self.else_lines[0] <= line <= self.else_lines[1]:
            return not self.absent_when_true
        if self.body_exits:
            return not self.absent_when_true
        return True


@dataclass
class Write:
    site: Site | None
    node: cst.CSTNode
    line: int
    end_line: int
    tainted_names: set[str]
    columns: list[str]
    models: list[str]
    kind: str  # "augassign" | "assign_attr" | "call" | "helper_call"
    decrement: bool = False
    guards: set[str] = field(default_factory=set)
    seq: tuple = ()
    # The value stored was computed from the value read. Without this a write
    # overwrites but cannot lose an update: `item.name = body.name` means the
    # same whatever the row held, and last-write-wins is what the client asked.
    derived: bool = False


@dataclass
class Scope:
    """The function currently being walked: the handler, or a helper it reached."""

    module: str
    # What `self` is in here. For an inherited method this is the class of the
    # object it was called on, not the class that happens to define it.
    receiver: ClassRef | None
    positions: Mapping
    # Execution position of the call that entered this function. Every seq
    # stamped inside starts with it, so helper contents sort exactly where the
    # call sits, at any depth.
    prefix: tuple = ()
    # Set when this function lives in another file: sites are then reported at
    # the handler-side call, where the suppression and the fix belong.
    anchor: tuple[int, int] | None = None
    instances: dict[str, ClassRef] = field(default_factory=dict)  # name -> class
    # Set alongside anchor, so a finding can say where the code really is.
    file: str = ""
    function: str = ""
    is_async: bool = False
    lines: list[str] = field(default_factory=list)


@dataclass
class Origin:
    """Where a site reported at a handler-side call actually sits."""

    file: str
    function: str
    is_async: bool
    start: int
    end: int
    snippet: str


@dataclass
class HandlerAnalysis:
    reads: list[Site] = field(default_factory=list)
    writes: list[Write] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    taints: dict[str, Taint] = field(default_factory=dict)
    guards: set[str] = field(default_factory=set)
    unresolved: list[str] = field(default_factory=list)
    dynamic_sql: bool = False
    commits: list[int] = field(default_factory=list)
    # Everything below is keyed by Helper.key.
    helpers: dict[str, Helper] = field(default_factory=dict)
    helper_calls: dict[str, int] = field(default_factory=dict)  # key -> line
    helper_call_nodes: dict[str, cst.Call] = field(default_factory=dict)
    helper_call_seq: dict[str, tuple] = field(default_factory=dict)
    helper_call_span: dict[str, tuple[int, int]] = field(default_factory=dict)
    helper_call_scope: dict[str, Scope] = field(default_factory=dict)
    helper_assign: dict[str, str] = field(default_factory=dict)  # helper -> bound name
    helper_receiver: dict[str, ClassRef | None] = field(default_factory=dict)
    # id(Site | Write | Decision) -> where it really is, for cross-file sites.
    origins: dict[int, Origin] = field(default_factory=dict)
    # Every call that carries a guard, so a rule can ask what it guards.
    guard_sites: list[Site] = field(default_factory=list)
    has_retry_wrapper: bool = False
    serializable: bool = False
    statement_lines: dict[int, int] = field(default_factory=dict)
    # True when part of the read-decide-write window was found by following a
    # call into a locally defined helper rather than inside the handler body.
    crossed_boundary: bool = False
    inlined_helpers: list[str] = field(default_factory=list)
    # An insert whose commit sits in a try that catches IntegrityError: the
    # unique constraint is doing the deciding, not the preceding lookup.
    integrity_guarded: bool = False
    # Calls whose SQL could not be resolved statically. Never treated as a
    # read or a write, but never treated as absent either.
    unresolved_sites: list[Site] = field(default_factory=list)


class HandlerVisitor(cst.CSTVisitor):
    """Walks one handler body in source order, building the analysis."""

    METADATA_DEPENDENCIES = (PositionProvider,)

    def __init__(
        self,
        positions,
        index: ProjectIndex | None = None,
        module: str = "",
        cls: str | None = None,
    ) -> None:
        self.index = index
        self.scope = Scope(
            module=module, receiver=(module, cls) if cls else None, positions=positions
        )
        self.analysis = HandlerAnalysis()
        self._seen_calls: set[int] = set()
        # One Site per Call node. The assignment binder and the call visitor
        # both classify the same node, and taint linking is by identity, so
        # handing out two Site objects for one call silently breaks every link.
        self._sites: dict[int, Site] = {}
        self._node_seq: dict[int, tuple] = {}
        self._tie_break = 0
        # The handler body is visited more than once (see analyze_handler): a
        # write whose taint only exists after a helper was inlined is invisible
        # on the first pass. These keep the second pass from double counting.
        self._seen_writes: set[tuple[int, str]] = set()
        self._seen_decisions: set[int] = set()
        self._inline_reads: dict[int, str] = {}

    # -- position helper --------------------------------------------------

    def _true_span(self, node: cst.CSTNode) -> tuple[int, int]:
        """Where the node sits in its own file. Ordering uses this."""
        try:
            pos = self.scope.positions[node]
            return pos.start.line, pos.end.line
        except (KeyError, Exception):  # pragma: no cover - metadata gap
            return 0, 0

    def _span(self, node: cst.CSTNode) -> tuple[int, int]:
        """Where the node is reported: the handler-side call for foreign code."""
        return self.scope.anchor or self._true_span(node)

    # -- call targets -----------------------------------------------------

    def _resolve_all(self, func: cst.BaseExpression) -> list[Target]:
        """The project functions this expression can call, when knowable."""
        if self.index is None:
            return []
        if isinstance(func, cst.Name):
            name = func.value
        elif isinstance(func, cst.Attribute):
            name = dotted(func)
            if "." not in name:  # `(await x()).first()`: the receiver is unknown
                return []
        else:
            return []
        scope = self.scope
        return self.index.resolve_call(scope.module, name, scope.receiver, scope.instances)

    def _resolve(self, func: cst.BaseExpression) -> Helper | None:
        targets = self._resolve_all(func)
        return targets[0][0] if targets else None

    def _note_origin(self, item: object, node: cst.CSTNode) -> None:
        scope = self.scope
        if scope.anchor is None or id(item) in self.analysis.origins:
            return
        start, end = self._true_span(node)
        snippet = "\n".join(scope.lines[start - 1 : end]).strip()[:400]
        self.analysis.origins[id(item)] = Origin(
            scope.file, scope.function, scope.is_async, start, end, snippet
        )

    def _note_helper_calls(
        self, targets: list[Target], node: cst.Call | None, span: tuple[int, int], seq: tuple
    ) -> None:
        """Record a call into project code, once per function it can reach.

        Several targets means an interface with several implementations. Each
        gets its own position just after the call, so their contents never
        interleave and each is ordered as if it were the one that ran.
        """
        analysis = self.analysis
        for alternative, (helper, receiver) in enumerate(targets):
            position = seq if alternative == 0 else (*seq[:-1], seq[-1] + alternative / 1000)
            analysis.helpers[helper.key] = helper
            analysis.helper_calls[helper.key] = span[0]
            if node is not None:
                analysis.helper_call_nodes.setdefault(helper.key, node)
            analysis.helper_call_seq.setdefault(helper.key, position)
            analysis.helper_call_span.setdefault(helper.key, span)
            analysis.helper_call_scope.setdefault(helper.key, self.scope)
            analysis.helper_receiver.setdefault(helper.key, receiver)

    def enter_function(self, node: cst.FunctionDef) -> None:
        """Parameters that carry a service instance, or a ``Depends`` loader.

        ``item: Item = Depends(get_item)`` runs ``get_item`` before the body,
        so it is treated as a call at the top of the function bound to ``item``.
        """
        if self.index is None:
            return
        self.scope.instances.update(self.index.param_classes(self.scope.module, node))
        params = [*node.params.params, *node.params.kwonly_params]
        for position, param in enumerate(params):
            call = self._depends_call(param)
            if call is None or not call.args:
                continue
            targets = self._resolve_all(call.args[0].value)
            if not targets:
                continue
            seq = (*self.scope.prefix, 0, position)
            self._note_helper_calls(targets, None, self._span(param), seq)
            for helper, _ in targets:
                self.analysis.helper_assign[helper.key] = param.name.value
            self._bind_instance(param.name.value, targets[0][0])

    def _depends_call(self, param: cst.Param) -> cst.Call | None:
        """``= Depends(fn)``, ``Annotated[T, Depends(fn)]``, or a module level
        alias of either: ``SessionDep = Annotated[Session, Depends(get_db)]``."""
        nodes: list[cst.CSTNode | None] = [param.default, param.annotation]
        if param.annotation is not None and self.index is not None:
            annotation = param.annotation.annotation
            if isinstance(annotation, cst.Name):
                nodes.append(self.index.alias(self.scope.module, annotation.value))
        for node in nodes:
            found = _find_depends(node) if node is not None else None
            if found is not None:
                return found
        return None

    def _bind_instance(self, name: str, helper: Helper) -> None:
        """``svc = get_service(db)`` with ``-> WalletService``: svc is ours."""
        if self.index is not None:
            ref = self.index.return_class(helper)
            if ref is not None:
                self.scope.instances[name] = ref

    def _seq_for(self, node: cst.CSTNode) -> tuple:
        """Execution order for one node, stable across re-visits.

        Derived from source position rather than a bare counter: bodies are
        walked more than once (helper inlining needs further passes), and a
        counter would hand the same statement a different, larger number each
        time, silently inverting every ordering check in the rules. Within one
        function, source position IS execution order. A node inside a helper
        carries the seq of the call that reached it as a prefix, and a tuple
        sorts after its own prefix and before the caller's next statement.
        """
        key = id(node)
        existing = self._node_seq.get(key)
        if existing is not None:
            return existing
        start, _ = self._true_span(node)
        self._tie_break += 1
        seq = (*self.scope.prefix, start, self._tie_break)
        self._node_seq[key] = seq
        return seq

    def _site_for(self, node: cst.Call) -> Site:
        existing = self._sites.get(id(node))
        if existing is not None:
            return existing
        start, end = self._span(node)
        site = classify_call(node, start, end)
        site.seq = self._seq_for(node)
        self._sites[id(node)] = site
        self._note_origin(site, node)
        return site

    def visit_Call(self, node: cst.Call) -> None:
        first_visit = id(node) not in self._seen_calls
        self._seen_calls.add(id(node))
        site = self._site_for(node)
        if not first_visit and site.role is not Role.write:
            return
        start, end = site.line, site.end_line

        if site.dynamic_sql:
            self.analysis.dynamic_sql = True
            if site not in self.analysis.unresolved_sites:
                self.analysis.unresolved_sites.append(site)
            self.analysis.unresolved.append(
                f"SQL constructed at runtime at line {start}, not analysable"
            )

        self.analysis.guards |= site.guards
        if site.guards and site not in self.analysis.guard_sites:
            self.analysis.guard_sites.append(site)

        if site.method in _COMMIT_METHODS:
            self.analysis.commits.append(start)

        # A call into project code is followed, whatever its name looks like:
        # `repo.first(...)` on our own repository class is not Session.first.
        targets = self._resolve_all(node.func)
        if targets:
            self._note_helper_calls(targets, node, (start, end), site.seq)
        elif site.role is Role.read:
            # `result.scalar_one_or_none()` names no model of its own; it
            # inherits the one from the statement it is unwrapping.
            if not site.models and site.receiver:
                origin = self.analysis.taints.get(site.receiver)
                if origin is not None:
                    site.models = list(origin.origin.models)
            if site not in self.analysis.reads:
                self.analysis.reads.append(site)
        elif site.role is Role.write:
            self._add_write(
                Write(
                    site=site,
                    node=node,
                    line=start,
                    end_line=end,
                    tainted_names=self._tainted_in(node),
                    columns=site.columns or column_names(node),
                    models=site.models,
                    kind="call",
                    guards=set(site.guards),
                    seq=self._seq_for(node),
                    derived=self._call_stores_read_value(site, node),
                )
            )

    # -- assignment and taint --------------------------------------------

    def visit_Assign(self, node: cst.Assign) -> None:
        start, end = self._span(node)
        value = node.value
        origin = self._read_origin(value)

        for target in node.targets:
            self._bind(target.target, origin, value, start, end)

    def visit_AnnAssign(self, node: cst.AnnAssign) -> None:
        if node.value is None:
            return
        start, end = self._span(node)
        self._bind(node.target, self._read_origin(node.value), node.value, start, end)

    def visit_AugAssign(self, node: cst.AugAssign) -> None:
        start, end = self._span(node)
        target = node.target
        tainted = self._tainted_in(target)
        if not tainted:
            return
        decrement = isinstance(node.operator, (cst.SubtractAssign, cst.DivideAssign))
        self._add_write(
            Write(
                site=None,
                node=node,
                line=start,
                end_line=end,
                tainted_names=tainted,
                columns=_attr_names(target),
                models=self._models_of(tainted),
                kind="augassign",
                seq=self._seq_for(node),
                decrement=decrement,
                derived=True,
            )
        )

    def _bind(
        self,
        target: cst.BaseExpression,
        origin: Site | None,
        value: cst.BaseExpression,
        start: int,
        end: int,
    ) -> None:
        # Assignment to an attribute of a tainted object is a write.
        if isinstance(target, cst.Attribute):
            tainted = self._tainted_in(target)
            if tainted:
                self._add_write(
                    Write(
                        site=None,
                        node=target,
                        line=start,
                        end_line=end,
                        tainted_names=tainted,
                        columns=_attr_names(target),
                        models=self._models_of(tainted),
                        kind="assign_attr",
                        seq=self._seq_for(target),
                        decrement=_is_decrement(value, target),
                        derived=bool(self._tainted_in(value)),
                    )
                )
            return

        if origin is None:
            # `item = await _load_item(session, item_id)`: remember which name
            # the helper's return value lands in, so the one-hop pass can bind
            # it to whatever that helper actually read.
            call = value.expression if isinstance(value, cst.Await) else value
            if isinstance(call, cst.Call) and isinstance(target, cst.Name):
                targets = self._resolve_all(call.func)
                if targets:
                    for helper, _ in targets:
                        self.analysis.helper_assign[helper.key] = target.value
                    self._bind_instance(target.value, targets[0][0])
                elif self.index is not None:
                    # `svc = WalletService(db)`: later `svc.withdraw()` is ours.
                    ref = self.index.resolve_class(self.scope.module, dotted(call.func))
                    if ref is not None:
                        self.scope.instances[target.value] = ref
            # Propagate taint through ANY expression built from a tainted
            # name: an alias, an attribute read (`s = item.stock`), arithmetic
            # (`new_stock = item.stock - qty`), or membership in a container
            # that is later iterated. Restricting this to aliases and
            # attributes missed the extremely common shape where the new value
            # is computed into a local and then written back.
            if isinstance(target, cst.Name):
                tainted = self._tainted_in(value)
                if tainted:
                    src = self.analysis.taints[next(iter(tainted))]
                    self.analysis.taints[target.value] = Taint(target.value, src.origin)
            return

        if isinstance(target, cst.Name):
            self.analysis.taints[target.value] = Taint(target.value, origin)
        elif isinstance(target, (cst.Tuple, cst.List)):
            for element in target.elements:
                if isinstance(element.value, cst.Name):
                    self.analysis.taints[element.value.value] = Taint(element.value.value, origin)

    def visit_For(self, node: cst.For) -> None:
        """`for row in rows:` keeps the taint on the loop variable."""
        tainted = self._tainted_in(node.iter)
        if not tainted:
            return
        src = self.analysis.taints[next(iter(tainted))]
        if isinstance(node.target, cst.Name):
            self.analysis.taints[node.target.value] = Taint(node.target.value, src.origin)
        elif isinstance(node.target, (cst.Tuple, cst.List)):
            for element in node.target.elements:
                if isinstance(element.value, cst.Name):
                    self.analysis.taints[element.value.value] = Taint(
                        element.value.value, src.origin
                    )

    # -- decisions --------------------------------------------------------

    def visit_If(self, node: cst.If) -> None:
        self._bind_inline_read(node.test)
        decision = self._record_decision(node.test, "if")
        if decision is None:
            return
        decision.absent_when_true = _absent_when_true(node.test)
        decision.body_lines = self._true_span(node.body)
        decision.body_exits = _always_exits(node.body)
        if node.orelse is not None:
            decision.else_lines = self._true_span(node.orelse)

    def _bind_inline_read(self, test: cst.BaseExpression) -> None:
        """`if db.query(X).first():` decides on a read that never got a name."""
        operand = test.expression if isinstance(test, cst.UnaryOperation) else test
        origin = self._read_origin(operand)
        if origin is not None:
            name = f"<read:{origin.line}>"
            self.analysis.taints[name] = Taint(name, origin)
            self._inline_reads[id(test)] = name

    def visit_Assert(self, node: cst.Assert) -> None:
        self._record_decision(node.test, "assert")

    def visit_IfExp(self, node: cst.IfExp) -> None:
        self._record_decision(node.test, "ternary")

    def visit_While(self, node: cst.While) -> None:
        self._record_decision(node.test, "if")

    def _record_decision(self, test: cst.BaseExpression, kind: str) -> Decision | None:
        tainted = self._tainted_in(test)
        inline = self._inline_reads.get(id(test))
        if inline:
            tainted.add(inline)
        if not tainted or id(test) in self._seen_decisions:
            return None
        self._seen_decisions.add(id(test))
        start, end = self._span(test)
        decision = Decision(
            node=test,
            line=start,
            end_line=end,
            tainted_names=tainted,
            columns=_attr_names(test),
            kind=kind,
            seq=self._seq_for(test),
            is_threshold=_has_ordering_comparison(test),
            is_existence=bool(inline) or _is_existence_test(test),
        )
        self.analysis.decisions.append(decision)
        self._note_origin(decision, test)
        return decision

    # -- retry / isolation detection --------------------------------------

    def visit_Try(self, node: cst.Try) -> None:
        for handler in node.handlers:
            if "IntegrityError" in _exception_names(handler.type):
                statements = list(node.body.body)
                body = cst.Module(body=statements).code.lower()  # type: ignore[arg-type]
                if any(t in body for t in ("commit", "flush", "insert", "add")):
                    self.analysis.integrity_guarded = True
        for handler in node.handlers:
            names = _exception_names(handler.type)
            body_src = _flatten_names(handler.body)
            catches_retryable = (
                bool(names & _RETRYABLE)
                or bool(_RETRYABLE_CODES & _string_constants(handler.body))
                or bool(_RETRYABLE_CODES & _string_constants(handler.type))
            )
            if catches_retryable and ({"retry", "continue", "again", "attempt"} & body_src):
                self.analysis.has_retry_wrapper = True
                self.analysis.guards.add(GUARD_RETRY_WRAPPER)

    # -- helpers ----------------------------------------------------------

    def _read_origin(self, value: cst.BaseExpression) -> Site | None:
        """If this expression is (or wraps) a read call, return its Site."""
        node = value
        if isinstance(node, cst.Await):
            node = node.expression
        if not isinstance(node, cst.Call) or self._resolve(node.func) is not None:
            return None
        site = self._site_for(node)
        if site.role is Role.read and site not in self.analysis.reads:
            # The assignment is visited before its right hand side, so record
            # the read here; visit_Call will reuse this same Site object.
            self.analysis.reads.append(site)
            self.analysis.guards |= site.guards
            if site.guards and site not in self.analysis.guard_sites:
                self.analysis.guard_sites.append(site)
        return site if site.role is Role.read else None

    def _add_write(self, write: Write) -> None:
        key = (id(write.node), write.kind)
        if key in self._seen_writes:
            return
        self._seen_writes.add(key)
        self.analysis.writes.append(write)
        self._note_origin(write, write.node)

    def _call_stores_read_value(self, site: Site, node: cst.Call) -> bool:
        """Does an UPDATE store something computed from the read?

        ORM add, delete and merge, and inserts, overwrite nothing. An UPDATE
        that takes the read value only in its WHERE clause (`Item.id == item.id`)
        stores the same thing whatever the row held.
        """
        if site.construct is None or not site.construct.startswith(("update", "raw_write")):
            return False
        values = [
            inner
            for inner in collect_calls(node)
            if isinstance(inner.func, cst.Attribute) and inner.func.attr.value == "values"
        ]
        if values:
            return any(self._tainted_in(arg.value) for call in values for arg in call.args)
        return bool(self._tainted_in(node))

    def _models_of(self, names: set[str]) -> list[str]:
        out: list[str] = []
        for name in names:
            taint = self.analysis.taints.get(name)
            if taint is None:
                continue
            for model in taint.origin.models:
                if model not in out:
                    out.append(model)
        return out

    def _tainted_in(self, node: cst.CSTNode) -> set[str]:
        found: set[str] = set()
        taints = self.analysis.taints

        class _V(cst.CSTVisitor):
            def visit_Name(self, name: cst.Name) -> None:
                if name.value in taints:
                    found.add(name.value)

        node.visit(_V())
        return found


# --------------------------------------------------------------------------
# Free helpers
# --------------------------------------------------------------------------


def _absent_when_true(test: cst.BaseExpression) -> bool | None:
    """Does this test being true mean the row was NOT found?"""
    if isinstance(test, cst.UnaryOperation) and isinstance(test.operator, cst.Not):
        return True
    if isinstance(test, cst.Comparison) and len(test.comparisons) == 1:
        target = test.comparisons[0]
        if isinstance(target.comparator, cst.Name) and target.comparator.value == "None":
            if isinstance(target.operator, cst.Is):
                return True
            if isinstance(target.operator, cst.IsNot):
                return False
    if isinstance(test, (cst.Name, cst.Attribute, cst.Call, cst.Await)):
        return False
    return None


def _always_exits(body: cst.BaseSuite) -> bool:
    """True when falling out of the end of this block is impossible."""
    statements = list(body.body)
    if not statements:
        return False
    last = statements[-1]
    if isinstance(last, cst.SimpleStatementLine):
        return any(isinstance(small, (cst.Raise, cst.Return)) for small in last.body)
    if isinstance(last, cst.SimpleStatementSuite):
        return any(isinstance(small, (cst.Raise, cst.Return)) for small in last.body)
    return False


def _attr_names(node: cst.CSTNode) -> list[str]:
    names: list[str] = []

    class _V(cst.CSTVisitor):
        def visit_Attribute(self, attr: cst.Attribute) -> None:
            if attr.attr.value not in names:
                names.append(attr.attr.value)

    node.visit(_V())
    return names


def _has_ordering_comparison(node: cst.CSTNode) -> bool:
    """`stock < qty` is a threshold; `item is None` is not."""
    found = False

    class _V(cst.CSTVisitor):
        def visit_Comparison(self, cmp: cst.Comparison) -> None:
            nonlocal found
            for target in cmp.comparisons:
                if isinstance(
                    target.operator,
                    (
                        cst.LessThan,
                        cst.LessThanEqual,
                        cst.GreaterThan,
                        cst.GreaterThanEqual,
                    ),
                ):
                    found = True

    node.visit(_V())
    return found


def _is_existence_test(node: cst.CSTNode) -> bool:
    """`if existing:` / `if row is None:` / `if not user:` -> create-if-absent."""
    if isinstance(node, cst.UnaryOperation) and isinstance(node.operator, cst.Not):
        return True
    if isinstance(node, cst.Name):
        return True
    if isinstance(node, cst.Comparison):
        for target in node.comparisons:
            if isinstance(target.operator, (cst.Is, cst.IsNot)):
                if isinstance(target.comparator, cst.Name) and target.comparator.value == "None":
                    return True
    return False


def _is_decrement(value: cst.BaseExpression, target: cst.BaseExpression) -> bool:
    """`item.stock = item.stock - qty` is a decrement written the long way."""
    if not isinstance(value, cst.BinaryOperation):
        return False
    if not isinstance(value.operator, (cst.Subtract, cst.Divide)):
        return False
    names = _attr_names(target)
    return bool(names) and names[0] in _attr_names(value.left)


def _exception_names(node: cst.BaseExpression | None) -> set[str]:
    if node is None:
        return set()
    names: set[str] = set()

    class _V(cst.CSTVisitor):
        def visit_Name(self, name: cst.Name) -> None:
            names.add(name.value)

    node.visit(_V())
    return names


def _flatten_names(node: cst.CSTNode) -> set[str]:
    names: set[str] = set()

    class _V(cst.CSTVisitor):
        def visit_Name(self, name: cst.Name) -> None:
            names.add(name.value.lower())

        def visit_Attribute(self, attr: cst.Attribute) -> None:
            names.add(attr.attr.value.lower())

    node.visit(_V())
    return names


def _string_constants(node: cst.CSTNode | None) -> set[str]:
    if node is None:
        return set()
    out: set[str] = set()

    class _V(cst.CSTVisitor):
        def visit_SimpleString(self, s: cst.SimpleString) -> None:
            value = string_literal(s)
            if value:
                out.add(value)

    node.visit(_V())
    return out


def _find_depends(node: cst.CSTNode) -> cst.Call | None:
    found: list[cst.Call] = []

    class _V(cst.CSTVisitor):
        def visit_Call(self, call: cst.Call) -> None:
            if dotted(call.func).rsplit(".", 1)[-1] in {"Depends", "Security"}:
                found.append(call)

    node.visit(_V())
    return found[0] if found else None


def _bind_parameters(visitor: HandlerVisitor, helper: Helper, call: cst.Call | None) -> None:
    """Map call site arguments onto helper parameter names, positionally and
    by keyword, so taint survives the hop."""
    if call is None:
        return
    params = [p.name.value for p in helper.node.params.params]
    if helper.cls and params:
        params = params[1:]  # self
    positional = [a for a in call.args if a.keyword is None]
    for index, arg in enumerate(positional):
        if index >= len(params):
            break
        _transfer(visitor, arg.value, params[index])
    for arg in call.args:
        if arg.keyword is not None and arg.keyword.value in params:
            _transfer(visitor, arg.value, arg.keyword.value)


def _transfer(visitor: HandlerVisitor, source: cst.BaseExpression, param: str) -> None:
    tainted = visitor._tainted_in(source)
    if not tainted:
        return
    origin = visitor.analysis.taints[next(iter(tainted))].origin
    visitor.analysis.taints[param] = Taint(param, origin)


def analyze_handler(
    node: cst.FunctionDef,
    positions,
    index: ProjectIndex | None = None,
    module: str = "",
    cls: str | None = None,
    max_hops: int = MAX_HOPS,
) -> HandlerAnalysis:
    """Analyse one handler, following calls into project code.

    FastAPI codebases routinely put the real work in a service function, a
    service class or a ``Depends`` loader, and refusing to look misses the bug
    entirely. Calls are followed ``max_hops`` deep, into any scanned module.
    Anything found across a call is reported at medium confidence, never high:
    the taint link across a call boundary is by parameter position and by the
    helper's first read, which is a good guess and not a proof.
    """
    visitor = HandlerVisitor(positions, index, module, cls)
    visitor.enter_function(node)
    node.body.visit(visitor)
    analysis = visitor.analysis

    if index is None or max_hops < 1:
        return analysis

    before = (len(analysis.reads), len(analysis.writes))
    root = visitor.scope
    scopes: dict[str, Scope] = {}
    visited: set[str] = set()

    def inline(key: str, depth: int) -> None:
        if key in visited or depth > max_hops:
            return
        visited.add(key)
        helper = analysis.helpers[key]
        info = index.load(helper.module)
        if info is None or helper.node is node:
            return
        caller = analysis.helper_call_scope[key]
        # Code in another file is reported at the call that reached it.
        anchor = caller.anchor
        if anchor is None and helper.module != module:
            anchor = analysis.helper_call_span[key]
        receiver = analysis.helper_receiver.get(key)
        if receiver is None and helper.cls:
            receiver = (helper.module, helper.cls)
        scope = Scope(
            module=helper.module,
            receiver=receiver,
            positions=info.positions,
            prefix=analysis.helper_call_seq[key],
            anchor=anchor,
            file=helper.file,
            function=helper.node.name.value,
            is_async=helper.node.asynchronous is not None,
            lines=info.source.splitlines() if anchor else [],
        )
        scopes[key] = scope
        # Bind the helper's parameters to the taint of the matching argument.
        # Without this the write inside the helper refers to a parameter name
        # the handler never tainted, and the read and the write never link.
        _bind_parameters(visitor, helper, analysis.helper_call_nodes.get(key))
        known = set(analysis.helper_calls)
        reads_before = len(analysis.reads)
        # Same visitor object: taint, sites and guards stay in one graph, which
        # is what links a read in the helper to a write in the helper and to
        # anything the handler already bound.
        visitor.scope = scope
        visitor.enter_function(helper.node)
        helper.node.body.visit(visitor)
        visitor.scope = root
        for child in [k for k in analysis.helper_calls if k not in known]:
            inline(child, depth + 1)
        # A helper that exists to fetch a row taints the name it was assigned
        # to at the call site, with the first read it or its callees made.
        bound = analysis.helper_assign.get(key)
        if bound and len(analysis.reads) > reads_before:
            analysis.taints[bound] = Taint(bound, analysis.reads[reads_before])
        analysis.inlined_helpers.append(key)

    for key in list(analysis.helper_calls):
        inline(key, 1)

    if analysis.inlined_helpers:
        # A write that depends on a name only tainted by an inlined helper is
        # invisible on the first pass, because that body was walked before the
        # helper was. Walk everything again until nothing new appears; seqs
        # are positional and the visitor dedupes, so this is idempotent.
        for _ in range(3):
            state = (len(analysis.taints), len(analysis.writes), len(analysis.decisions))
            node.body.visit(visitor)
            for key in analysis.inlined_helpers:
                visitor.scope = scopes[key]
                analysis.helpers[key].node.body.visit(visitor)
            visitor.scope = root
            if state == (len(analysis.taints), len(analysis.writes), len(analysis.decisions)):
                break

    if (len(analysis.reads), len(analysis.writes)) != before and analysis.inlined_helpers:
        analysis.crossed_boundary = True
    return analysis
