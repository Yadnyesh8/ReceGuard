"""async_shared_memory and file_toctou: check-then-act outside the database.

    value = CACHE.get(key, 0)          path = DIR / name
    await anything()                   if path.exists(): 409
    CACHE[key] = value + 1             path.write_text(owner)

Process memory and the file system have no row lock, so nothing the database
does helps. In an ``async def`` the window only exists if the coroutine can
yield between the check and the write; without an ``await`` there the event
loop cannot interleave another request. A ``def`` handler runs in a thread
pool and is always exposed. A ``with``/``async with`` on a lock that covers
both ends, or an exclusive create (``open(p, "x")``, ``O_EXCL``), clears it.

The handler and the project functions it calls are laid out as one list of
steps in execution order, with every name rewritten to what it stands for:
``app.store:CACHE`` for a module level object wherever it was imported,
``#2:value`` for a local of the second function entered. A check in one helper
and a write in another then meet on the same name.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace

import libcst as cst

from ...contracts import GUARD_NO_AWAIT, Confidence, Finding, Pattern
from ..dataflow import MAX_HOPS, Origin, Scope
from ..matchers import GUARD_LOCK, dotted, string_literal
from .base import RuleContext, register

GUARD_EXCLUSIVE_CREATE = "exclusive_create"

_MUTATORS = {
    "setdefault",
    "update",
    "pop",
    "popitem",
    "append",
    "add",
    "extend",
    "insert",
    "remove",
    "discard",
    "clear",
}
_REMOVERS = {"pop", "popitem", "remove", "discard", "clear"}
_FILE_CHECKS = {"exists", "is_file", "isfile", "is_dir", "isdir"}
_FILE_WRITES = {
    "write_text",
    "write_bytes",
    "touch",
    "mkdir",
    "rename",
    "replace",
    "unlink",
    "makedirs",
    "remove",
}
_OPENERS = {"open", "io.open", "aiofiles.open", "os.open"}
_WRITE_FLAGS = {"O_CREAT", "O_WRONLY", "O_RDWR"}


@dataclass
class _Frame:
    """One function, entered from one call."""

    id: int
    layout: _Layout
    scope: Scope
    local: set[str]
    globals: set[str]
    names: dict[str, str] = field(default_factory=dict)  # parameter -> caller's name
    paths: dict[str, str] = field(default_factory=dict)  # local -> path it was built from
    call: str = ""  # stands for this function's result in the caller
    threaded: bool = False


@dataclass
class _Step:
    index: int
    frame: _Frame
    header: list[cst.CSTNode]
    node: cst.CSTNode
    locks: frozenset[int]
    mentions: set[str]
    binds: set[str] = field(default_factory=set)
    yields: bool = False


@dataclass(frozen=True)
class _Access:
    kind: Pattern
    resource: str
    label: str
    exclusive: bool = False
    removes: bool = False
    plain: bool = False  # `COUNT = ...`, as opposed to a change inside an object


@register("shared_state")
def detect(ctx: RuleContext) -> list[Finding]:
    steps = _Layout(ctx).run()
    writes = [(step, access) for step in steps for access in _writes(step)]
    if not writes:
        return []
    findings: list[Finding] = []
    seen: set[tuple[str, bool]] = set()
    for read in steps:
        for access in _reads(read, {w.resource for _, w in writes if w.plain}):
            for finding in _windows(ctx, steps, read, access, writes):
                key = (finding.columns[0], finding.suppressed)
                if key not in seen:
                    seen.add(key)
                    findings.append(finding)
    for finding in _controls(ctx, steps, writes):
        key = (finding.columns[0], True)
        if key not in seen:
            seen.add(key)
            findings.append(finding)
    return findings


def _controls(ctx, steps, writes) -> Iterator[Finding]:
    """Writes that need no earlier check, as rules/control.py records for SQL:
    an exclusive create, and a read and write with no await between them."""
    for step, write in writes:
        if write.exclusive:
            yield _finding(ctx, write, write, step, None, step, False, GUARD_EXCLUSIVE_CREATE)
        elif _on_loop(step) and not step.yields and write.kind == "async_shared_memory":
            reads_itself = any(isinstance(s, cst.AugAssign) for s in getattr(step.node, "body", []))
            if reads_itself or any(a.resource == write.resource for a in _reads(step, set())):
                yield _finding(ctx, write, write, step, None, step, True, GUARD_NO_AWAIT)


def _on_loop(step: _Step) -> bool:
    return step.frame.scope.is_async and not step.frame.threaded


def _windows(ctx, steps, read: _Step, access: _Access, writes) -> Iterator[Finding]:
    """The writes that act on what ``read`` saw, up to the first exposed one."""
    seen = {*read.binds}
    decision: _Step | None = read if isinstance(read.node, (cst.If, cst.While)) else None
    claimed = False  # checked and taken in one step: what follows is the owner's
    for step in steps[read.index + 1 :]:
        informed = bool(step.mentions & seen)
        for at, write in writes:
            if at is not step or (write.kind, write.resource) != (access.kind, access.resource):
                continue
            if decision is None and (access.kind == "file_toctou" or not informed):
                continue
            if claimed and write.removes:  # `except: SEEN.discard(key)` gives it back
                continue
            between = steps[read.index + 1 : step.index + 1]
            is_async = _on_loop(read)
            if is_async and not any(s.yields or s.frame.threaded for s in between):
                yield _finding(ctx, access, write, read, decision, step, True, GUARD_NO_AWAIT)
                claimed = claimed or decision is not None
                continue
            guard = GUARD_LOCK if read.locks & step.locks else None
            if write.exclusive:
                guard = GUARD_EXCLUSIVE_CREATE
            yield _finding(ctx, access, write, read, decision, step, is_async, guard)
            if guard is None:
                return
        if informed:
            seen |= step.binds
        if decision is None and isinstance(step.node, (cst.If, cst.While)):
            if informed or (access.resource in step.mentions and _looks_inside(step)):
                decision = step


def _finding(ctx, access, write, read, decision, step, is_async, guard) -> Finding:
    where = "process memory" if access.kind == "async_shared_memory" else "the file system"
    prefix = "memory" if access.kind == "async_shared_memory" else "file"
    certain = (decision or not is_async) and read.frame is step.frame and not write.plain
    parts = [read, decision, step]
    lines = [p and (p.frame.scope.anchor or _span(p))[0] for p in parts]
    return ctx.report_lines(
        pattern=access.kind,
        lines=tuple(lines),
        places=[p and _origin(p) for p in parts],
        resource=f"{prefix}:{access.label}",
        guard=guard,
        confidence=Confidence.high if certain else Confidence.medium,
        explanation=(
            f"'{access.label}' in {where} is read, then written"
            + (" under a check of what was read" if decision else " from what was read")
            + ", with "
            + ("an await" if is_async else "a thread switch")
            + " possible in between"
            + ("" if guard else " and no lock held across both")
            if guard not in {GUARD_NO_AWAIT, GUARD_EXCLUSIVE_CREATE}
            else f"'{access.label}' in {where} is checked and written in one step"
            + (", with no await in between" if guard == GUARD_NO_AWAIT else "")
        ),
    )


def _span(step: _Step) -> tuple[int, int]:
    position = step.frame.scope.positions[step.node]
    return position.start.line, position.end.line


def _origin(step: _Step) -> Origin:
    scope = step.frame.scope
    start, end = _span(step)
    if not isinstance(step.node, cst.SimpleStatementLine):
        end = start  # the header; the body has steps of its own
    return Origin(
        file=scope.file,
        function=scope.function,
        is_async=scope.is_async,
        start=start,
        end=end,
        snippet="\n".join(scope.lines[start - 1 : end]).strip()[:400],
        chain=scope.chain,
        foreign=scope.anchor is not None,
    )


# -- laying the call tree out as steps ---------------------------------------


class _Layout:
    def __init__(self, ctx: RuleContext) -> None:
        self.ctx = ctx
        self.steps: list[_Step] = []
        self.frames = 0
        self.entered: list[str] = []

    def run(self) -> list[_Step]:
        root = self.ctx.analysis.root
        if root is None or self.ctx.index is None:
            return []
        node = self.ctx.handler.node
        self._body(node.body.body, self._frame(root, node), frozenset())
        return self.steps

    def _frame(self, scope: Scope, node: cst.FunctionDef, **extra) -> _Frame:
        local, globals_ = _bound_names(node)
        self.frames += 1
        return _Frame(self.frames, self, scope, local, globals_, **extra)

    def _step(self, frame, header, node, locks, *, yields=False) -> _Step:
        for part in _walk(header):
            if isinstance(part, cst.Call):
                self._enter(part, frame, header, locks)
        step = _Step(
            index=len(self.steps),
            frame=frame,
            header=header,
            node=node,
            locks=locks,
            mentions=set(self._mentions(header, frame)),
            yields=yields or any(self._yields(part) for part in _walk(header)),
        )
        for small in getattr(node, "body", []) if _is_simple(node) else []:
            if isinstance(small, cst.Return):
                step.binds.add(frame.call)
            for target, value in _assignments(small):
                if isinstance(target, (cst.Name, cst.Tuple, cst.List)):
                    names = (self.name(cst.Name(n), frame) for n in _target_names(target))
                    step.binds |= {name for name in names if name}
                if isinstance(target, cst.Name) and value is not None:
                    path = self.path(value, frame)
                    if path:
                        frame.paths[target.value] = path
        self.steps.append(step)
        return step

    def _body(self, body, frame: _Frame, locks: frozenset[int]) -> None:
        for stmt in body:
            if isinstance(stmt, (cst.FunctionDef, cst.ClassDef)):
                continue
            if isinstance(stmt, cst.SimpleStatementLine):
                self._step(frame, [stmt], stmt, locks)
                continue
            header: list[cst.CSTNode] = []
            inner = locks
            if isinstance(stmt, (cst.If, cst.While)):
                header = [stmt.test]
            elif isinstance(stmt, cst.For):
                header = [stmt.iter]
            elif isinstance(stmt, cst.With):
                header = [item.item for item in stmt.items]
                if id(stmt) in self.ctx.analysis.lock_blocks:
                    inner = locks | {id(stmt)}
            is_async = getattr(stmt, "asynchronous", None) is not None
            self._step(frame, header, stmt, locks, yields=is_async)
            for block in _blocks(stmt):
                if isinstance(block, cst.If):  # elif: a test of its own
                    self._body([block], frame, inner)
                elif isinstance(block, cst.SimpleStatementSuite):
                    self._step(frame, list(block.body), block, inner)
                else:
                    self._body(block.body, frame, inner)

    def _enter(self, node: cst.Call, frame: _Frame, header, locks) -> None:
        """Splice in the project function this call runs, before its caller."""
        found = self.ctx.analysis.call_targets.get(id(node))
        if found is None or len(self.entered) >= MAX_HOPS:
            return
        # ponytail: an interface with several implementations follows the first;
        # laying out alternatives needs branches in the step list.
        call, ((helper, receiver), *_) = found
        info = self.ctx.index.load(helper.module) if self.ctx.index else None
        if info is None or helper.key in self.entered:
            return
        caller = frame.scope
        anchor = caller.anchor
        if anchor is None and helper.file != caller.file:
            at = caller.positions[node]
            anchor = (at.start.line, at.end.line)
        scope = replace(
            caller,
            module=helper.module,
            receiver=receiver,
            positions=info.positions,
            anchor=anchor,
            chain=(*caller.chain, f"{helper.file}:{helper.name}"),
            file=helper.file,
            function=helper.node.name.value,
            is_async=helper.node.asynchronous is not None,
            lines=info.source.splitlines(),
        )
        inner = self._frame(
            scope,
            helper.node,
            call=f"call:{id(node)}",
            threaded=frame.threaded or call is not node,
        )
        if ".<locals>." in helper.key:  # it sees the locals of the function around it
            for free in frame.local - inner.local:
                known = self.name(cst.Name(free), frame)
                if known:
                    inner.names[free] = known
            inner.paths.update({k: v for k, v in frame.paths.items() if k not in inner.local})
        params = helper.node.params
        names = [p.name.value for p in (*params.posonly_params, *params.params)]
        if helper.cls and names:
            # `store.take()` on a module level object: its attributes are shared.
            owner = call.func.value if isinstance(call.func, cst.Attribute) else None
            shared = self.name(owner, frame) if owner is not None else None
            if shared:
                inner.names[names[0]] = shared
            names = names[1:]
        positional = [a.value for a in call.args if a.keyword is None and not a.star]
        passed = list(zip(names, positional, strict=False))
        passed += [(a.keyword.value, a.value) for a in call.args if a.keyword is not None]
        for param, value in passed:
            known, path = self.name(value, frame), self.path(value, frame)
            if known:
                inner.names[param] = known
            if path:
                inner.paths[param] = path
            if not known:
                self.steps.append(
                    _Step(
                        index=len(self.steps),
                        frame=frame,
                        header=[],
                        node=node,
                        locks=locks,
                        mentions=set(self._mentions([value], frame)),
                        binds={f"#{inner.id}:{param}"},
                    )
                )
        self.entered.append(helper.key)
        self._body(helper.node.body.body, inner, locks)
        self.entered.pop()

    def _yields(self, node: cst.CSTNode) -> bool:
        """Can another request run here? Awaiting a project coroutine is only a
        yield if something inside it is, and those steps are laid out too."""
        if not isinstance(node, cst.Await):
            return False
        found = self.ctx.analysis.call_targets.get(id(node.expression))
        return found is None or found[0] is not node.expression

    # -- names ---------------------------------------------------------------

    def _mentions(self, nodes, frame: _Frame) -> Iterator[str]:
        for node in _walk(nodes):
            if isinstance(node, cst.Call):
                yield f"call:{id(node)}"
            if isinstance(node, (cst.Name, cst.Attribute)):
                name = self.name(node, frame)
                if name:
                    yield name

    def name(self, expr: cst.CSTNode, frame: _Frame) -> str | None:
        """What a plain name or attribute chain refers to, project-wide."""
        base = expr
        while isinstance(base, cst.Attribute):
            base = base.value
        if not isinstance(base, cst.Name) or not isinstance(expr, cst.BaseExpression):
            return None
        head, *rest = dotted(expr).split(".")
        if head in frame.names:
            return ".".join([frame.names[head], *rest])
        if head in frame.local:
            return f"#{frame.id}:{dotted(expr)}"
        index, module, parts = self.ctx.index, frame.scope.module, [head, *rest]
        for _ in range(4):  # re-exports
            info = index.load(module) if index else None
            if index is None or info is None or not parts or parts[0] not in info.imports:
                break
            source, symbol = info.imports[parts[0]]
            inside = index.find(f"{source}.{symbol}") if symbol else index.find(source)
            if inside:
                module, parts = inside, parts[1:]
                continue
            target = index.find(source) if symbol else None
            if not target or not symbol:
                break
            module, parts = target, [symbol, *parts[1:]]
        return f"{module}:{'.'.join(parts)}"

    def path(self, expr: cst.CSTNode, frame: _Frame) -> str | None:
        """A file path by how it was built, so ``DIR / name`` written twice is
        one path."""
        if isinstance(expr, cst.Name) and expr.value in frame.paths:
            return frame.paths[expr.value]
        if isinstance(expr, (cst.Name, cst.Attribute)):
            return self.name(expr, frame)
        if isinstance(expr, cst.SimpleString):
            return repr(string_literal(expr))
        if isinstance(expr, cst.BinaryOperation) and isinstance(expr.operator, cst.Divide):
            parts = [self.path(expr.left, frame), self.path(expr.right, frame)]
        elif isinstance(expr, cst.FormattedString):
            parts = [
                part.value
                if isinstance(part, cst.FormattedStringText)
                else self.path(
                    cst.ensure_type(part, cst.FormattedStringExpression).expression, frame
                )
                for part in expr.parts
            ]
        elif isinstance(expr, cst.Call) and expr.args:
            if dotted(expr.func).rsplit(".", 1)[-1] not in {"Path", "str", "join"}:
                return None
            parts = [self.path(arg.value, frame) for arg in expr.args]
            if len(parts) == 1:
                return parts[0]
        else:
            return None
        return "/".join(p or "" for p in parts) if all(parts) else None


# -- what one step reads and writes -------------------------------------------


def _reads(step: _Step, plain: set[str]) -> Iterator[_Access]:
    """Every look at shared state. ``plain`` are the names some step rebinds."""
    stores = {id(target) for target in _stores(step.node)}
    for node in _walk(step.header):
        if isinstance(node, cst.Attribute) and node.attr.value in _FILE_CHECKS:
            # `path.exists()` and `to_thread(path.exists)`; os.path.exists(p) is below.
            yield from _file(step, node.value)
        if isinstance(node, cst.Call):
            func = node.func
            method = dotted(func)
            if method.startswith(("os.path.", "path.")) and node.args:
                if method.rsplit(".", 1)[-1] in _FILE_CHECKS:
                    yield from _file(step, node.args[0].value)
            if isinstance(func, cst.Attribute) and func.attr.value == "get":
                yield from _memory(step, func.value)
            elif method == "len" and node.args:
                yield from _memory(step, node.args[0].value)
        elif isinstance(node, cst.Subscript) and id(node) not in stores:
            yield from _memory(step, node.value)
        elif isinstance(node, cst.ComparisonTarget):
            if isinstance(node.operator, (cst.In, cst.NotIn)):
                yield from _memory(step, node.comparator)
        elif isinstance(node, (cst.Name, cst.Attribute)) and id(node) not in stores:
            for access in _memory(step, node):
                if access.resource in plain:
                    yield access


def _writes(step: _Step) -> Iterator[_Access]:
    for target in _stores(step.node):
        if isinstance(target, cst.Subscript):
            yield from _memory(step, target.value)
        elif isinstance(target, cst.Attribute) or (
            isinstance(target, cst.Name) and target.value in step.frame.globals
        ):
            yield from _memory(step, target, plain=True)
    for node in _walk(step.header):
        if isinstance(node, cst.Attribute):
            if node.attr.value in _MUTATORS:
                yield from _memory(step, node.value, removes=node.attr.value in _REMOVERS)
            if node.attr.value in _FILE_WRITES:
                yield from _file(step, node.value)
        if isinstance(node, cst.Call):
            yield from _file_call(step, node)


def _file_call(step: _Step, call: cst.Call) -> Iterator[_Access]:
    name = dotted(call.func)
    method = name.rsplit(".", 1)[-1]
    first = call.args[0].value if call.args else None
    flags = {n.attr.value if isinstance(n, cst.Attribute) else n.value for n in _names(call)}
    if name in _OPENERS and first is not None:
        mode = _mode(call, 1) or ""
        if set(mode) & set("wax") or flags & _WRITE_FLAGS:
            yield from _file(step, first, exclusive="x" in mode or "O_EXCL" in flags)
    elif method == "open" and isinstance(call.func, cst.Attribute):  # path.open("w")
        mode = _mode(call, 0) or ""
        if set(mode) & set("wax"):
            yield from _file(step, call.func.value, exclusive="x" in mode)
    elif name.split(".")[0] in {"os", "shutil"} and method in {*_FILE_WRITES, "move", "copy"}:
        for arg in call.args[:2]:
            yield from _file(step, arg.value)


def _memory(
    step: _Step, owner: cst.CSTNode, *, plain: bool = False, removes: bool = False
) -> Iterator[_Access]:
    name = step.frame.layout.name(owner, step.frame)
    if name and not name.startswith("#"):
        label = name.partition(":")[2]
        yield _Access("async_shared_memory", name, label, plain=plain, removes=removes)


def _file(step: _Step, owner: cst.CSTNode, *, exclusive: bool = False) -> Iterator[_Access]:
    path = step.frame.layout.path(owner, step.frame)
    if path:
        label = dotted(owner) if isinstance(owner, (cst.Name, cst.Attribute)) else _code(owner)
        yield _Access("file_toctou", path, label, exclusive=exclusive)


def _looks_inside(step: _Step) -> bool:
    return any(
        isinstance(n, (cst.Call, cst.Subscript, cst.ComparisonTarget)) for n in _walk(step.header)
    )


def _mode(call: cst.Call, position: int) -> str | None:
    for i, arg in enumerate(call.args):
        if (arg.keyword and arg.keyword.value == "mode") or (arg.keyword is None and i == position):
            return string_literal(arg.value)
    return None


# -- syntax helpers -----------------------------------------------------------


def _blocks(stmt) -> list:
    blocks = [getattr(stmt, "body", None)]
    orelse = getattr(stmt, "orelse", None)
    if isinstance(orelse, cst.If):
        blocks.append(orelse)
    elif orelse is not None:
        blocks.append(orelse.body)
    if isinstance(stmt, (cst.Try, cst.TryStar)):
        blocks += [h.body for h in stmt.handlers]
        if stmt.finalbody is not None:
            blocks.append(stmt.finalbody.body)
    return [
        b for b in blocks if isinstance(b, (cst.If, cst.IndentedBlock, cst.SimpleStatementSuite))
    ]


def _bound_names(fn: cst.FunctionDef) -> tuple[set[str], set[str]]:
    ps = fn.params
    names = {p.name.value for p in (*ps.params, *ps.kwonly_params, *ps.posonly_params)}
    globals_: set[str] = set()

    class Visitor(cst.CSTVisitor):
        def visit_FunctionDef(self, node):
            return node is fn

        def visit_Global(self, node):
            globals_.update(n.name.value for n in node.names)

        def visit_AssignTarget(self, node):
            names.update(_target_names(node.target))

        def visit_AnnAssign(self, node):
            names.update(_target_names(node.target))

        def visit_NamedExpr(self, node):
            names.update(_target_names(node.target))

        def visit_For(self, node):
            names.update(_target_names(node.target))

        def visit_CompFor(self, node):
            names.update(_target_names(node.target))

        def visit_AsName(self, node):
            names.update(_target_names(node.name))

    fn.visit(Visitor())
    return names - globals_, globals_


def _target_names(target) -> set[str]:
    if isinstance(target, cst.Name):
        return {target.value}
    if isinstance(target, (cst.Tuple, cst.List)):
        return {n for el in target.elements for n in _target_names(el.value)}
    return set()


def _is_simple(node) -> bool:
    return isinstance(node, (cst.SimpleStatementLine, cst.SimpleStatementSuite))


def _assignments(small) -> Iterator[tuple[cst.CSTNode, cst.CSTNode | None]]:
    if isinstance(small, cst.Assign):
        yield from ((t.target, small.value) for t in small.targets)
    elif isinstance(small, (cst.AugAssign, cst.AnnAssign)):
        yield small.target, small.value


def _stores(stmt) -> Iterator[cst.CSTNode]:
    for small in stmt.body if _is_simple(stmt) else []:
        yield from (target for target, _ in _assignments(small))
        if isinstance(small, cst.Del):
            yield small.target


def _names(node) -> Iterator[cst.Name | cst.Attribute]:
    return (n for n in _walk([node]) if isinstance(n, (cst.Name, cst.Attribute)))


def _code(node) -> str:
    return cst.Module(body=[]).code_for_node(node.with_changes(lpar=[], rpar=[]))


def _walk(nodes):
    stack = list(nodes)
    while stack:
        node = stack.pop()
        if isinstance(node, (cst.FunctionDef, cst.Lambda, cst.ClassDef)):
            continue
        yield node
        stack.extend(node.children)
