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

import builtins
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import libcst as cst
import libcst.matchers as m
from libcst.metadata import PositionProvider

from .matchers import (
    GUARD_RETRY_WRAPPER,
    Role,
    Site,
    admits_several,
    assignments,
    atomic_columns,
    builds_statement,
    classify_call,
    collect_calls,
    column_names,
    conditions,
    dotted,
    fresh_lock,
    is_version_column,
    model_names,
    names_a_lock,
    set_columns,
    string_literal,
)
from .project import Helper

if TYPE_CHECKING:
    from .project import ClassRef, ProjectIndex, Target

# How far a call chain is followed out of the handler. Three covers
# route -> service -> repository; past that the taint links are too loose to
# trust and the finding would be noise.
MAX_HOPS = 3

# Functions that run their first argument somewhere else: `run_in_threadpool(f, x)`.
_RUNNERS = {"to_thread": 0, "run_in_threadpool": 0, "run_sync": 0, "run_in_executor": 1}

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
    # For an UPDATE statement: what it sets, which of those the database
    # computes itself, which were computed here from an earlier read, and which
    # columns its WHERE tests. ``pinned``: the WHERE requires the row to still
    # hold what was read, by version column or by value.
    sets: set[str] = field(default_factory=set)
    atomic: set[str] = field(default_factory=set)
    stale: set[str] = field(default_factory=set)
    tests: set[str] = field(default_factory=set)
    pinned: bool = False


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
    key: str = ""  # Helper.key; empty for the handler
    chain: tuple[str, ...] = ()  # "file:function" from the handler to here
    locks: frozenset[int] = frozenset()  # held by the callers of this function
    file: str = ""
    function: str = ""
    is_async: bool = False
    lines: list[str] = field(default_factory=list)


@dataclass
class Origin:
    """Where a site actually sits, and how the handler got there."""

    file: str
    function: str
    is_async: bool
    start: int
    end: int
    snippet: str
    chain: tuple[str, ...]
    foreign: bool  # in another file, so reported at a handler-side call


@dataclass
class HandlerAnalysis:
    reads: list[Site] = field(default_factory=list)
    writes: list[Write] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    taints: dict[str, Taint] = field(default_factory=dict)
    guards: set[str] = field(default_factory=set)
    unresolved: list[str] = field(default_factory=list)
    dynamic_sql: bool = False
    commits: list[tuple] = field(default_factory=list)  # seq of each commit
    # Statement seq -> ids of the lock blocks it runs under, callers included.
    held: dict[tuple, frozenset[int]] = field(default_factory=dict)
    lock_blocks: set[int] = field(default_factory=set)  # id(With) on a shared lock
    # id(Site) of every UPDATE whose result something looks at.
    checked: set[int] = field(default_factory=set)
    # id(Call) -> what it runs, with the call as that function sees it.
    call_targets: dict[int, tuple[cst.Call, list[Target]]] = field(default_factory=dict)
    root: Scope | None = None  # the handler itself
    # Everything below is keyed by Helper.key.
    helpers: dict[str, Helper] = field(default_factory=dict)
    helper_calls: dict[str, int] = field(default_factory=dict)  # key -> line
    helper_call_nodes: dict[str, cst.Call] = field(default_factory=dict)
    helper_call_seq: dict[str, tuple] = field(default_factory=dict)
    helper_call_span: dict[str, tuple[int, int]] = field(default_factory=dict)
    helper_call_scope: dict[str, Scope] = field(default_factory=dict)
    helper_call_locks: dict[str, frozenset[int]] = field(default_factory=dict)
    helper_assign: dict[str, str] = field(default_factory=dict)  # helper -> bound name
    helper_receiver: dict[str, ClassRef | None] = field(default_factory=dict)
    # id(Site | Write | Decision) -> where it really is.
    origins: dict[int, Origin] = field(default_factory=dict)
    # Every call that carries a guard, so a rule can ask what it guards.
    guard_sites: list[Site] = field(default_factory=list)
    has_retry_wrapper: bool = False
    # True when part of the read-decide-write window was found by following a
    # call into a locally defined helper rather than inside the handler body.
    crossed_boundary: bool = False
    inlined_helpers: list[str] = field(default_factory=list)
    # An insert whose commit sits in a try that catches IntegrityError: the
    # unique constraint is doing the deciding, not the preceding lookup.
    integrity_guarded: bool = False
    # id(With) -> the request data its lock is keyed by; empty for one lock for all.
    lock_keys: dict[int, set[str]] = field(default_factory=dict)
    # id(read Site) -> the request data that picks its row.
    row_keys: dict[int, set[str]] = field(default_factory=dict)
    # Commits and rollbacks the request carries on from: row locks end there.
    releases: list[tuple] = field(default_factory=list)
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
        node: cst.FunctionDef | None = None,
    ) -> None:
        self.index = index
        info = index.load(module) if index is not None else None
        file = info.file if info else ""
        name = node.name.value if node is not None else ""
        self.scope = Scope(
            module=module,
            receiver=(module, cls) if cls else None,
            positions=positions,
            chain=(f"{file}:{f'{cls}.' if cls else ''}{name}",),
            file=file,
            function=name,
            is_async=node is not None and node.asynchronous is not None,
            lines=info.source.splitlines() if info else [],
        )
        self.analysis = HandlerAnalysis(root=self.scope)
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
        self._seen_writes: dict[tuple[int, str], Write] = {}
        self._seen_decisions: set[int] = set()
        self._inline_reads: dict[int, set[str]] = {}
        self._dead_ends: set[int] = set()  # calls in a branch that returns or raises
        self._called: dict[tuple, set[str]] = {}  # function prefix -> names it calls
        self._local_functions: dict[tuple, Helper] = {}
        # What a local was built from, for tracing a key back to the request.
        self._values: dict[tuple, list[tuple[tuple, cst.CSTNode]]] = {}
        self._modules: dict[tuple, str] = {(): module}
        self._closures: dict[tuple, tuple] = {}  # nested function -> the one around it
        self._injected: set[tuple] = set()  # parameters filled by Depends
        self._lock_items: dict[int, list[tuple[tuple, cst.CSTNode]]] = {}
        # Construct calls already accounted for by the statement around them.
        self._absorbed: set[int] = set()
        self._lock_stack: list[int] = []
        # Per function, keyed by (Scope.prefix, name).
        self._statements: dict[tuple, Site] = {}  # stmt = update(X)...
        self._built: dict[tuple, list[str]] = {}  # row = Model(...)
        self._fresh_locks: set[tuple] = set()  # lock = asyncio.Lock()
        self._results: dict[tuple, set[int]] = {}  # name -> id(Site) it came from
        self._returned: dict[str, set[int]] = {}  # Helper.key -> same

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
        local = self._local_functions.get(self._named(name))
        if local is not None:
            return [(local, None)]
        return self.index.resolve_call(scope.module, name, scope.receiver, scope.instances)

    def _resolve(self, func: cst.BaseExpression) -> Helper | None:
        targets = self._resolve_all(func)
        return targets[0][0] if targets else None

    def _note_origin(self, item: object, node: cst.CSTNode) -> None:
        scope = self.scope
        if id(item) in self.analysis.origins:
            return
        start, end = self._true_span(node)
        snippet = "\n".join(scope.lines[start - 1 : end]).strip()[:400]
        self.analysis.origins[id(item)] = Origin(
            scope.file,
            scope.function,
            scope.is_async,
            start,
            end,
            snippet,
            scope.chain,
            scope.anchor is not None,
        )

    def _held(self) -> frozenset[int]:
        return self.scope.locks | frozenset(self._lock_stack)

    def _named(self, name: str) -> tuple:
        return (self.scope.prefix, name)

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
            analysis.helper_call_locks.setdefault(helper.key, self._held())
            analysis.helper_receiver.setdefault(helper.key, receiver)

    def enter_function(self, node: cst.FunctionDef) -> None:
        """Parameters that carry a service instance, or a ``Depends`` loader.

        ``item: Item = Depends(get_item)`` runs ``get_item`` before the body,
        so it is treated as a call at the top of the function bound to ``item``.
        """
        self._called[self.scope.prefix] = {
            dotted(_effective(call).func) for call in collect_calls(node.body)
        }
        if self.index is None:
            return
        self.scope.instances.update(self.index.param_classes(self.scope.module, node))
        params = [*node.params.params, *node.params.kwonly_params]
        for position, param in enumerate(params):
            call = self._depends_call(param)
            if call is not None:
                self._injected.add(self._named(param.name.value))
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

    def visit_FunctionDef(self, node: cst.FunctionDef) -> bool:
        """A function defined in here runs where it is called, not where it is
        written: ``await asyncio.to_thread(create_slot)``. One that is only
        handed to code we cannot see is read in place, as if it ran at once."""
        name, scope = node.name.value, self.scope
        if self.index is None or name not in self._called.get(scope.prefix, ()):
            return True
        key = f"{scope.key or f'{scope.module}:{scope.function}'}.<locals>.{name}"
        self._local_functions[self._named(name)] = Helper(key, name, node, scope.module, scope.file)
        return False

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
        self.analysis.held[seq] = self._held()
        return seq

    def _site_for(self, node: cst.Call) -> Site:
        existing = self._sites.get(id(node))
        if existing is not None:
            return existing
        start, end = self._span(node)
        site = classify_call(node, start, end)
        site.seq = self._seq_for(node)
        self._complete(site, node)
        self._sites[id(node)] = site
        self._note_origin(site, node)
        return site

    def _complete(self, site: Site, node: cst.Call) -> None:
        """Fill in what this call only names: ``scalar(stmt)``, ``add(row)``."""
        for inner in collect_calls(node):
            for arg in inner.args:
                if not isinstance(arg.value, cst.Name):
                    # `scalar(members.where(...))` still runs what `members` is.
                    base = _base_name(arg.value)
                    built = self._statements.get(self._named(base)) if base else None
                    if built is not None and built.role is not Role.write:
                        _inherit(site, built)
                    continue
                built = self._statements.get(self._named(arg.value.value))
                if built is not None and built.role is Role.write:
                    # `scalar(stmt)` where stmt is an UPDATE ... RETURNING.
                    if site.role is Role.read:
                        site.role = Role.unknown
                    site.target_name = arg.value.value
                elif built is not None:
                    _inherit(site, built)
                    if site.role is Role.unknown and site.target_name == arg.value.value:
                        site.role, site.construct = Role.read, "select"
                elif site.construct in {"orm_add", "orm_add_all", "orm_delete"}:
                    site.models = site.models or list(
                        self._built.get(self._named(arg.value.value), [])
                    )

    def _absorb(self, site: Site, node: cst.Call) -> None:
        """One statement is one site. ``execute(select(X))`` also contains
        ``select(X)``, and ``execute(...).scalar_one()`` contains ``execute``."""
        for inner in collect_calls(node):
            if inner is not node and builds_statement(inner):
                self._absorbed.add(id(inner))
        if site.role is Role.read:
            self._absorbed |= {id(inner) for inner in collect_calls(node.func)}

    def visit_Call(self, node: cst.Call) -> None:
        first_visit = id(node) not in self._seen_calls
        self._seen_calls.add(id(node))
        call = _effective(node)
        targets = self._resolve_all(call.func)
        if id(node) in self._absorbed and not targets:
            return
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

        if site.method == "commit":
            self.analysis.commits.append(site.seq)
        if site.method in {"commit", "rollback"} and id(node) not in self._dead_ends:
            self.analysis.releases.append(site.seq)

        # A call into project code is followed, whatever its name looks like:
        # `repo.first(...)` on our own repository class is not Session.first.
        if targets:
            self.analysis.call_targets[id(node)] = (call, targets)
            self._note_helper_calls(targets, call, (start, end), site.seq)
        elif site.role is Role.read:
            self._absorb(site, node)
            # `result.scalar_one_or_none()` names no model of its own; it
            # inherits the one from the statement it is unwrapping.
            if not site.models and site.receiver:
                origin = self.analysis.taints.get(site.receiver)
                if origin is not None:
                    site.models = list(origin.origin.models)
            if site not in self.analysis.reads:
                self.analysis.reads.append(site)
        elif site.role is Role.write:
            self._absorb(site, node)
            tests = conditions(node)
            sets, atomic = set_columns(node), atomic_columns(node)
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
                    sets=sets,
                    atomic=atomic,
                    stale={
                        column
                        for column, value in assignments(node).items()
                        if column not in atomic and self._tainted_in(value)
                    },
                    tests={column for column, _ in tests} - {"id", "pk"},
                    pinned=any(
                        value is not None
                        and (is_version_column(column) or bool(self._tainted_in(value)))
                        for column, value in tests
                        if column not in {"id", "pk"} and not column.endswith("_id")
                    ),
                )
            )

    # -- locks and transactions -------------------------------------------

    def _shared_lock(self, expr: cst.BaseExpression) -> bool:
        """Is this a lock two requests would both have to take?"""
        if not isinstance(expr, cst.Name):
            return names_a_lock(expr)
        if self._named(expr.value) in self._fresh_locks:
            return False
        alias = self.index.alias(self.scope.module, expr.value) if self.index else None
        if admits_several(alias):
            return False
        return names_a_lock(expr) or (alias is not None and fresh_lock(alias))

    def _lock_helper(self, expr: cst.BaseExpression) -> bool:
        """``hold(key)``: a ``@contextmanager`` of ours that yields under a lock."""
        if not isinstance(expr, cst.Call):
            return False
        for helper, _ in self._resolve_all(expr.func):
            wrapped = any("contextmanager" in dotted(d.decorator) for d in helper.node.decorators)
            if wrapped and _yields_under_lock(helper.node):
                return True
        return False

    def visit_With(self, node: cst.With) -> None:
        locks = [
            item.item
            for item in node.items
            if self._shared_lock(item.item) or self._lock_helper(item.item)
        ]
        if locks:
            self.analysis.lock_blocks.add(id(node))
            self._lock_stack.append(id(node))
            self._lock_items[id(node)] = [
                (self.scope.prefix, part) for lock in locks for part in _key_parts(lock)
            ]

    # -- which request data picks this lock, or this row? ------------------

    def trace_keys(self) -> None:
        for block, parts in self._lock_items.items():
            self.analysis.lock_keys[block] = self._sources(parts)
        for read in self.analysis.reads:
            if isinstance(read.node, cst.Call):
                prefix = read.seq[:-2]
                self.analysis.row_keys[id(read)] = self._sources([(prefix, read.node)])

    def _sources(self, parts: list[tuple[tuple, cst.CSTNode]]) -> set[str]:
        """The names these expressions come down to once locals and parameters
        are followed back: ``user_id`` in a service is ``body.user_id``."""
        found: set[str] = set()
        seen: set[int] = set()
        queue = list(parts)
        while queue:
            prefix, node = queue.pop()
            if id(node) in seen:
                continue
            seen.add(id(node))
            for name in _data_names(node):
                head, at = name.split(".")[0], prefix
                while (at, head) not in self._values and at in self._closures:
                    at = self._closures[at]
                if (at, head) in self._values:
                    queue += self._values[(at, head)]
                elif name in {"self", "cls"} or (name == head and (at, head) in self._injected):
                    continue  # the session, a client: not something a row has
                elif not self._module_level(at, head):
                    found.add(name)
        return found

    def _module_level(self, prefix: tuple, name: str) -> bool:
        info = self.index.load(self._modules.get(prefix, "")) if self.index else None
        known = (info.imports, info.functions, info.classes, info.aliases) if info else ()
        return hasattr(builtins, name) or any(name in names for names in known)

    def leave_With(self, original_node: cst.With) -> None:
        if self._lock_stack and self._lock_stack[-1] == id(original_node):
            self._lock_stack.pop()
        # `with session.begin():` commits on the way out.
        opened = {dotted(item.item).rsplit(".", 1)[-1] for item in original_node.items}
        if "begin" in opened:
            self._tie_break += 1
            seq = (*self.scope.prefix, self._true_span(original_node)[1], self._tie_break)
            self.analysis.held[seq] = self._held() | (
                {id(original_node)} & self.analysis.lock_blocks
            )
            self.analysis.commits.append(seq)
            self.analysis.releases.append(seq)

    # -- does anything look at an UPDATE's result? -------------------------

    def _result_sites(self, expr: cst.CSTNode) -> set[int]:
        """The write statements whose result this expression carries."""
        found: set[int] = set()
        visitor = self

        class _V(cst.CSTVisitor):
            def visit_Name(self, name: cst.Name) -> None:
                found.update(visitor._results.get(visitor._named(name.value), ()))

            def visit_Call(self, call: cst.Call) -> None:
                for helper, _ in visitor._resolve_all(_effective(call).func):
                    found.update(visitor._returned.get(helper.key, ()))
                site = visitor._site_for(call)
                if site.role is Role.write:
                    found.add(id(site))
                elif site.target_name:
                    built = visitor._statements.get(visitor._named(site.target_name))
                    if built is not None:
                        found.add(id(built))

        expr.visit(_V())
        return found

    def visit_Return(self, node: cst.Return) -> None:
        if node.value is None:
            return
        sites = self._result_sites(node.value)
        if self.scope.key:
            self._returned.setdefault(self.scope.key, set()).update(sites)
        else:
            self.analysis.checked |= sites

    # -- assignment and taint --------------------------------------------

    def visit_Assign(self, node: cst.Assign) -> None:
        start, end = self._span(node)
        value = node.value
        origin = self._read_origin(value)
        self._name_value(node.targets[0].target, value)

        for target in node.targets:
            self._bind(target.target, origin, value, start, end)

    def _name_value(self, target: cst.BaseExpression, value: cst.BaseExpression) -> None:
        """Remember what a local stands for when it is not a database value."""
        if not isinstance(target, cst.Name):
            return
        name = self._named(target.value)
        self._note_value(name, self.scope.prefix, value)
        if fresh_lock(value):
            self._fresh_locks.add(name)
        sites = self._result_sites(value)
        if sites:
            self._results.setdefault(name, set()).update(sites)
        if not isinstance(value, cst.Call):
            return
        base = _base_name(value.func)
        earlier = self._statements.get(self._named(base)) if base else None
        if builds_statement(value):
            site = self._site_for(value)
            if site.role is not Role.write:
                # A select being built reads nothing until it is executed.
                site.construct = "select"
                self._absorbed |= {id(call) for call in collect_calls(value)}
            self._statements[name] = site
        elif earlier is not None:  # stmt = stmt.where(...)
            site = self._site_for(value)
            _inherit(site, earlier)
            site.construct = earlier.construct
            self._statements[name] = site
        elif isinstance(value.func, cst.Name) and (models := model_names(value.func)):
            self._built[name] = models

    def _note_value(self, name: tuple, prefix: tuple, value: cst.CSTNode) -> None:
        known = self._values.setdefault(name, [])
        if all(value is not seen for _, seen in known):
            known.append((prefix, value))

    def visit_AnnAssign(self, node: cst.AnnAssign) -> None:
        if node.value is None:
            return
        self._name_value(node.target, node.value)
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
        if (
            isinstance(target, cst.Tuple)
            and isinstance(value, cst.Tuple)
            and len(target.elements) == len(value.elements)
        ):  # sender, receiver = rows[a], rows[b]
            for name, part in zip(target.elements, value.elements, strict=True):
                self._bind(name.value, self._read_origin(part.value), part.value, start, end)
            return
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
                call = _effective(call)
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
                    sources = [self.analysis.taints[n] for n in sorted(tainted)]
                    self.analysis.taints[target.value] = Taint(
                        target.value,
                        sources[0].origin,
                        set(_attr_names(value)).union(*(t.attributes for t in sources)),
                    )
            return

        if isinstance(target, cst.Name):
            self.analysis.taints[target.value] = Taint(target.value, origin, set(origin.selected))
        elif isinstance(target, (cst.Tuple, cst.List)):
            for element in target.elements:
                if isinstance(element.value, cst.Name):
                    self.analysis.taints[element.value.value] = Taint(element.value.value, origin)

    def visit_For(self, node: cst.For) -> None:
        """`for row in rows:` keeps the taint on the loop variable."""
        for name in _exception_names(node.target):
            self._note_value(self._named(name), self.scope.prefix, node.iter)
        tainted = self._tainted_in(node.iter)
        if not tainted:
            return
        src = self.analysis.taints[min(tainted)]
        if isinstance(node.target, cst.Name):
            self.analysis.taints[node.target.value] = Taint(node.target.value, src.origin)
        elif isinstance(node.target, (cst.Tuple, cst.List)):
            for element in node.target.elements:
                if isinstance(element.value, cst.Name):
                    self.analysis.taints[element.value.value] = Taint(
                        element.value.value, src.origin
                    )

    # -- decisions --------------------------------------------------------

    def visit_ExceptHandler(self, node: cst.ExceptHandler) -> None:
        if _always_exits(node.body):
            self._dead_ends |= {id(call) for call in collect_calls(node.body)}

    def visit_If(self, node: cst.If) -> None:
        if _always_exits(node.body):
            self._dead_ends |= {id(call) for call in collect_calls(node.body)}
        decision = self._record_decision(node.test, "if")
        if decision is None:
            return
        decision.absent_when_true = _absent_when_true(node.test)
        decision.body_lines = self._true_span(node.body)
        decision.body_exits = _always_exits(node.body)
        if node.orelse is not None:
            decision.else_lines = self._true_span(node.orelse)

    def _bind_inline_reads(self, test: cst.BaseExpression) -> set[str]:
        """`if db.query(X).first():` and `if await repo.count(db) >= 5:` decide
        on a read that never got a name. Give it one."""
        names = self._inline_reads.setdefault(id(test), set())
        for call in _outer_calls(test):
            name = f"<read:{id(call)}>"
            targets = self._resolve_all(_effective(call).func)
            if targets:
                for helper, _ in targets:  # bound once the helper has been read
                    self.analysis.helper_assign.setdefault(helper.key, name)
                    if self.analysis.helper_assign[helper.key] == name:
                        names.add(name)
                continue
            origin = self._read_origin(call)
            if origin is not None:
                self.analysis.taints[name] = Taint(name, origin, set(origin.selected))
                names.add(name)
        return names & self.analysis.taints.keys()

    def visit_Comparison(self, node: cst.Comparison) -> None:
        self.analysis.checked |= {
            site for part in (node.left, *node.comparisons) for site in self._named_results(part)
        }

    def _named_results(self, node: cst.CSTNode) -> set[int]:
        """``result.rowcount == 0`` anywhere, not the ``==`` inside a WHERE."""
        found: set[int] = set()
        for name in _exception_names(node):  # every Name under the node
            found |= self._results.get(self._named(name), set())
        return found

    def visit_Assert(self, node: cst.Assert) -> None:
        self._record_decision(node.test, "assert")

    def visit_IfExp(self, node: cst.IfExp) -> None:
        self._record_decision(node.test, "ternary")

    def visit_While(self, node: cst.While) -> None:
        self._record_decision(node.test, "if")

    def _record_decision(self, test: cst.BaseExpression, kind: str) -> Decision | None:
        self.analysis.checked |= self._result_sites(test)
        inline = self._bind_inline_reads(test)
        tainted = self._tainted_in(test) | inline
        if not tainted or id(test) in self._seen_decisions:
            return None
        self._seen_decisions.add(id(test))
        start, end = self._span(test)
        decision = Decision(
            node=test,
            line=start,
            end_line=end,
            tainted_names=tainted,
            columns=_attr_names(test)
            + sorted({c for n in tainted for c in self.analysis.taints[n].attributes}),
            kind=kind,
            seq=self._seq_for(test),
            is_threshold=_has_ordering_comparison(test),
            is_existence=(bool(inline) and isinstance(test, (cst.Call, cst.Await)))
            or _is_existence_test(test),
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
        node: cst.CSTNode = value
        if isinstance(node, cst.DictComp):  # {i: await s.get(Item, i) for i in ids}
            node = node.value
        elif isinstance(node, (cst.ListComp, cst.SetComp, cst.GeneratorExp)):
            node = node.elt
        if isinstance(node, cst.Await):
            node = node.expression
        if not isinstance(node, cst.Call) or self._resolve(_effective(node).func) is not None:
            return None
        site = self._site_for(node)
        if id(node) in self._absorbed:
            return None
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
        known = self._seen_writes.get(key)
        if known is not None:  # a later pass knows about more taint
            known.tainted_names |= write.tainted_names
            known.stale |= write.stale
            known.derived |= write.derived
            known.pinned |= write.pinned
            return
        self._seen_writes[key] = write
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
        values = assignments(node)
        if values:
            return any(self._tainted_in(value) for value in values.values())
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


def _effective(call: cst.Call) -> cst.Call:
    """``run_in_threadpool(buy, db, 3)`` runs ``buy(db, 3)``."""
    at = _RUNNERS.get(dotted(call.func).rsplit(".", 1)[-1])
    if at is None or len(call.args) <= at or call.args[at].keyword is not None:
        return call
    return cst.Call(func=call.args[at].value, args=call.args[at + 1 :])


def _base_name(expr: cst.CSTNode) -> str | None:
    """``members`` in ``members.where(...).limit(1)``."""
    while isinstance(expr, (cst.Attribute, cst.Call)):
        expr = expr.value if isinstance(expr, cst.Attribute) else expr.func
    return expr.value if isinstance(expr, cst.Name) else None


def _inherit(site: Site, built: Site) -> None:
    """What a call knows about the statement it runs, or extends."""
    site.guards |= built.guards
    site.columns += [c for c in built.columns if c not in site.columns]
    site.models += [m for m in built.models if m not in site.models]
    site.selected |= built.selected
    site.aggregate |= built.aggregate


def _outer_calls(node: cst.CSTNode) -> list[cst.Call]:
    """The calls whose results a test compares, not the ones inside them."""
    found: list[cst.Call] = []

    class _V(cst.CSTVisitor):
        def visit_Call(self, call: cst.Call) -> bool:
            found.append(call)
            return False

    node.visit(_V())
    return found


def _key_parts(lock: cst.BaseExpression) -> list[cst.CSTNode]:
    """What picks one lock out of many: ``locks[key]``, ``redis.lock(key)``."""
    parts: list[cst.CSTNode] = []
    current: cst.CSTNode = lock
    while isinstance(current, (cst.Call, cst.Subscript, cst.Attribute)):
        if isinstance(current, cst.Call):
            parts += [arg.value for arg in current.args]
            current = current.func
        else:
            if isinstance(current, cst.Subscript):
                parts += current.slice
            current = current.value
    return parts


def _data_names(node: cst.CSTNode) -> set[str]:
    """Every name or attribute chain read under a node, keywords left out."""
    found: set[str] = set()

    class _V(cst.CSTVisitor):
        def visit_Arg(self, arg: cst.Arg) -> bool:
            arg.value.visit(self)
            return False

        def visit_Attribute(self, attr: cst.Attribute) -> bool:
            if isinstance(attr.value, (cst.Name, cst.Attribute)):
                found.add(dotted(attr))
                return False
            attr.value.visit(self)
            return False

        def visit_Name(self, name: cst.Name) -> None:
            found.add(name.value)

    node.visit(_V())
    return found


def _yields_under_lock(node: cst.FunctionDef) -> bool:
    fresh: set[str] = set()
    found = False

    class _V(cst.CSTVisitor):
        def visit_Assign(self, assign: cst.Assign) -> None:
            if fresh_lock(assign.value):
                fresh.update(dotted(target.target) for target in assign.targets)

        def visit_With(self, block: cst.With) -> None:
            nonlocal found
            held = any(
                names_a_lock(item.item) and dotted(item.item) not in fresh for item in block.items
            )
            found = found or (held and bool(m.findall(block.body, m.Yield())))

    node.visit(_V())
    return found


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


def _exception_names(node: cst.CSTNode | None) -> set[str]:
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


def _bind_parameters(
    visitor: HandlerVisitor, helper: Helper, call: cst.Call | None, caller: tuple, callee: tuple
) -> None:
    """Map call site arguments onto helper parameter names, positionally and
    by keyword, so taint survives the hop. ``caller`` and ``callee`` are the
    two functions' Scope prefixes."""
    if call is None:
        return
    params = [p.name.value for p in (*helper.node.params.params, *helper.node.params.kwonly_params)]
    if helper.cls and params:
        params = params[1:]  # self
    positional = [a.value for a in call.args if a.keyword is None]
    passed = list(zip(params, positional, strict=False))
    passed += [
        (arg.keyword.value, arg.value)
        for arg in call.args
        if arg.keyword is not None and arg.keyword.value in params
    ]
    for param, value in passed:
        _transfer(visitor, value, param)
        visitor._note_value((callee, param), caller, value)
        if isinstance(value, cst.Name):
            built = visitor._statements.get((caller, value.value))
            if built is not None:
                visitor._statements[(callee, param)] = built


def _transfer(visitor: HandlerVisitor, source: cst.BaseExpression, param: str) -> None:
    tainted = visitor._tainted_in(source)
    if not tainted:
        return
    first = visitor.analysis.taints[min(tainted)]
    visitor.analysis.taints[param] = Taint(
        param, first.origin, set(_attr_names(source)) | first.attributes
    )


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
    visitor = HandlerVisitor(positions, index, module, cls, node)
    visitor.enter_function(node)
    node.body.visit(visitor)
    analysis = visitor.analysis

    if index is None or max_hops < 1:
        visitor.trace_keys()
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
            key=key,
            chain=(*caller.chain, f"{helper.file}:{helper.name}"),
            locks=analysis.helper_call_locks[key],
            file=helper.file,
            function=helper.node.name.value,
            is_async=helper.node.asynchronous is not None,
            lines=info.source.splitlines(),
        )
        scopes[key] = scope
        visitor._modules[scope.prefix] = helper.module
        if ".<locals>." in key:
            visitor._closures[scope.prefix] = caller.prefix
        # Bind the helper's parameters to the taint of the matching argument.
        # Without this the write inside the helper refers to a parameter name
        # the handler never tainted, and the read and the write never link.
        _bind_parameters(
            visitor, helper, analysis.helper_call_nodes.get(key), caller.prefix, scope.prefix
        )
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
            first = analysis.reads[reads_before]
            analysis.taints[bound] = Taint(bound, first, set(first.selected))
        analysis.inlined_helpers.append(key)

    for key in list(analysis.helper_calls):
        inline(key, 1)

    def progress() -> tuple[int, ...]:
        returned = sum(map(len, visitor._returned.values()))
        found = (analysis.taints, analysis.writes, analysis.decisions, analysis.checked)
        return (*map(len, found), len(visitor._results), returned)

    if analysis.inlined_helpers:
        # A write that depends on a name only tainted by an inlined helper is
        # invisible on the first pass, because that body was walked before the
        # helper was. Walk everything again until nothing new appears; seqs
        # are positional and the visitor dedupes, so this is idempotent.
        for _ in range(3):
            state = progress()
            node.body.visit(visitor)
            for key in analysis.inlined_helpers:
                visitor.scope = scopes[key]
                analysis.helpers[key].node.body.visit(visitor)
            visitor.scope = root
            if state == progress():
                break

    if (len(analysis.reads), len(analysis.writes)) != before and analysis.inlined_helpers:
        analysis.crossed_boundary = True
    visitor.trace_keys()
    return analysis
