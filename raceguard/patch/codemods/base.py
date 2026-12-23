"""Shared machinery for the strategy codemods.

Statements are found once, on the original tree, because position metadata does
not survive a rebuild. The rewrite happens in the innermost block that holds the
read, the decision and the write, so a handler that works inside
``with Session(engine) as session:`` keeps its ``with``.

A strategy that does not fit raises ``Bail``. Nothing is then changed, and
``propose`` tries the next strategy.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, TypeGuard

import libcst as cst
import libcst.matchers as m
from libcst.codemod import CodemodContext, VisitorBasedCodemodCommand
from libcst.codemod.visitors import AddImportsVisitor
from libcst.metadata import PositionProvider


class Bail(Exception):
    """This strategy cannot be written for this handler; the message says why."""


@dataclass
class PatchTarget:
    """Everything a codemod needs to find its statements again."""

    handler: str
    read_line: int
    write_line: int
    decision_line: int | None = None
    model: str = "Item"
    column: str = "stock"
    key_columns: Sequence[str] = ()
    pk: str | None = "id"  # None when the primary key spans several columns
    computed: frozenset[str] = frozenset()  # model attributes that are not columns
    pk_value: str = "item_id"  # the expression the handler already uses
    amount: str = "amount"  # the quantity subtracted or compared, for the examples
    version_column: str = "version"
    lock_key: str = '"raceguard"'  # a SQL-quotable expression
    is_async: bool = True
    session: str = "session"
    # False when the value the lock needs could not be recovered from the
    # handler. A diff naming an invented local is worse than no diff at all.
    resolved_key: bool = True


@dataclass
class RowWrite:
    """``row.column = value``, ``row.column += value`` or ``row.column -= value``."""

    index: int
    row: str
    column: str
    op: str  # "", "+" or "-"
    value: cst.BaseExpression


class StrategyCommand(VisitorBasedCodemodCommand):
    """Base for every strategy transformer. ``rewrite`` returns the new block."""

    METADATA_DEPENDENCIES = (PositionProvider,)

    def __init__(self, context: CodemodContext, target: PatchTarget) -> None:
        super().__init__(context)
        self.target = target
        self.notes: list[str] = []
        self.body: list[Any] = []
        self.after: list[cst.CSTNode] = []  # what runs once the block is done
        self.read = 0
        self.write = 0
        self.decision: int | None = None
        self.session = target.session
        self.await_kw = "await " if target.is_async else ""
        self._module = cst.Module(body=[])
        self._imports: list[tuple[str, str]] = []

    def rewrite(self) -> list[cst.BaseStatement]:
        raise NotImplementedError

    def leave_Module(self, original: cst.Module, updated: cst.Module) -> cst.Module:
        self._module = original
        try:
            block = self._locate(original)
            body = self.rewrite()
        except Bail as reason:
            self.notes.append(str(reason))
            return updated
        for module, name in self._imports:
            AddImportsVisitor.add_needed_import(self.context, module, name)
        return cst.ensure_type(original.with_deep_changes(block, body=body), cst.Module)

    # -- location ----------------------------------------------------------

    def _locate(self, module: cst.Module) -> cst.CSTNode:
        target = self.target
        ends = [target.read_line, target.write_line]
        found = None
        if target.decision_line is not None:
            found = self._innermost(module, [*ends, target.decision_line])
        found = found or self._innermost(module, ends)
        if found is None:
            # One end is in a helper of this file: use the line that calls it.
            ends = [self._called_from(module, line) for line in ends]
            found = self._innermost(module, ends)
        if found is None:
            raise Bail("the read and the write are not in one function")
        block, function, self.after = found
        self.body = list(block.body)
        self.read, self.write = self._index(ends[0]), self._index(ends[1])
        if target.decision_line is not None:
            self.decision = self._index(target.decision_line, missing=None)

        source = self.code(function)
        for methods in ("commit|flush|rollback", "execute|scalars?|refresh"):
            called = re.search(rf"([A-Za-z_][\w.]*)\.(?:{methods})\(", source)
            if called:
                self.session = called.group(1)
                break
        read = self.code(self.body[self.read])
        if "await " in read:
            self.await_kw = "await "
        elif f"{self.session}." in read:  # a sync session, even in an async def
            self.await_kw = ""
        return block

    def _called_from(self, module: cst.Module, line: int) -> int:
        """``line``, or where the handler calls the function that contains it."""
        functions = {
            node.name.value: node
            for node in m.findall(module, m.FunctionDef())
            if self._is_def(node)
        }
        handler = functions.pop(self.target.handler, None)
        for name, node in functions.items():
            start, end = self.span(node)
            if handler is not None and start <= line <= end:
                calls = m.findall(handler, m.Call(func=m.Name(name)))
                if len(calls) == 1:
                    return self.span(calls[0])[0]
        return line

    @staticmethod
    def _is_def(node: cst.CSTNode) -> TypeGuard[cst.FunctionDef]:
        return isinstance(node, cst.FunctionDef)

    def _innermost(self, module: cst.Module, lines: list[int]):
        block: cst.Module | cst.IndentedBlock = module
        function: cst.FunctionDef | None = None
        after: list[cst.CSTNode] = []
        while True:
            for index, statement in enumerate(block.body):
                blocks = list(_inner_blocks(statement))
                inner = next((b for b in blocks if self._covers(b, lines)), None)
                if inner is None:
                    continue
                if isinstance(statement, cst.FunctionDef):
                    function, after = statement, []
                else:
                    after += [*(b for b in blocks if b is not inner), *block.body[index + 1 :]]
                block = inner
                break
            else:
                return None if function is None else (block, function, after)

    def _covers(self, block: cst.IndentedBlock, lines: list[int]) -> bool:
        first, last = self.span(block.body[0])[0], self.span(block.body[-1])[1]
        return all(first <= line <= last for line in lines)

    def _index(self, line: int, missing: int | None = 0) -> int:
        for index, statement in enumerate(self.body):
            start, end = self.span(statement)
            if start <= line <= end:
                return index
        return missing  # type: ignore[return-value]

    def span(self, node: cst.CSTNode) -> tuple[int, int]:
        position = self.get_metadata(PositionProvider, node)
        return position.start.line, position.end.line

    # -- reading the handler -------------------------------------------------

    def code(self, node: cst.CSTNode) -> str:
        return self._module.code_for_node(node).strip()

    def loaded_names(self) -> list[tuple[int, str]]:
        """The name the read is bound to, then any row unwrapped from it:
        ``result = session.execute(...)``, ``item = result.scalar_one_or_none()``."""
        name = _assigned_name(self.body[self.read])
        if name is None:
            return []
        names = [(self.read, name)]
        for index in range(self.read + 1, len(self.body)):
            row = _assigned_name(self.body[index])
            if row and re.match(rf"\w+\s*=\s*{name}\.\w+\(", self.code(self.body[index])):
                names.append((index, row))
        return names

    def row_writes(self) -> list[RowWrite]:
        found = []
        for index, statement in enumerate(self.body):
            if not isinstance(statement, cst.SimpleStatementLine) or len(statement.body) != 1:
                continue
            small, op = statement.body[0], ""
            if isinstance(small, cst.AugAssign):
                left: cst.BaseExpression = small.target
                if isinstance(small.operator, cst.AddAssign):
                    op = "+"
                elif isinstance(small.operator, cst.SubtractAssign):
                    op = "-"
                else:
                    continue
            elif isinstance(small, cst.Assign) and len(small.targets) == 1:
                left = small.targets[0].target
            else:
                continue
            if isinstance(left, cst.Attribute) and isinstance(left.value, cst.Name):
                found.append(RowWrite(index, left.value.value, left.attr.value, op, small.value))
        return found

    def primary_key(self) -> str:
        if self.target.pk is None:
            raise Bail(f"{self.target.model} has a primary key of several columns")
        return self.target.pk

    # -- writing the change --------------------------------------------------

    def add_import(self, module: str, name: str) -> None:
        source = self._module.code
        taken = (
            rf"(?m)^\s*(?:async\s+)?(?:def|class)\s+{name}\b|^\s*{name}\s*=(?!=)|\bas\s+{name}\b"
        )
        other = [
            hit
            for hit in m.findall(self._module, m.ImportFrom())
            if isinstance(hit, cst.ImportFrom)
            and not isinstance(hit.names, cst.ImportStar)
            and any(alias.name.value == name for alias in hit.names)
            and self.code(hit).split()[1] != module
        ]
        if re.search(taken, source) or (other and module != "starlette.exceptions"):
            raise Bail(f"this file already uses the name {name!r} for something else")
        self._imports.append((module, name))

    def result_name(self, at: int) -> str:
        """``result``, unless the handler still needs its own."""
        return "outcome" if "result" in _referenced_names(self.later(at)) else "result"

    def later(self, at: int, drop: Collection[int] = ()) -> list[cst.CSTNode]:
        kept = [s for i, s in enumerate(self.body) if i > at and i not in drop]
        return [*kept, *self.after]

    def refresh(self, row: str, column: str, at: int, drop: Collection[int]) -> str:
        """Reload ``row`` after an UPDATE when later code depends on what changed."""
        if not any(_needs_fresh(s, row, column) for s in self.later(at, drop)):
            return ""
        self.notes.append(
            f"{row} was read before the UPDATE and is stale afterwards; a "
            f"refresh is emitted so later code sees the committed value"
        )
        return (
            f"# The row changed inside the UPDATE above, so the copy read\n"
            f"# earlier is stale; refresh it before using it again.\n"
            f"{self.await_kw}{self.session}.refresh({row})\n"
        )

    def swap(self, at: int, drop: Collection[int], source: str) -> list[cst.BaseStatement]:
        """Put ``source`` at ``at`` and remove ``drop``. Everything else stays: a
        ledger row recorded between the check and the write is part of the handler."""
        new: list[Any] = list(cst.parse_module(source).body)
        leading = getattr(self.body[at], "leading_lines", ())
        if at in drop and leading and leading[0].comment is None:
            blank = cst.EmptyLine(indent=False)
            new[0] = new[0].with_changes(leading_lines=[blank, *new[0].leading_lines])
        body: list[cst.BaseStatement] = []
        for index, statement in enumerate(self.body):
            if index == at:
                body.extend(new)
            if index not in drop:
                body.append(statement)
        return body


def _inner_blocks(statement: cst.CSTNode) -> Iterator[cst.IndentedBlock]:
    parts = [
        statement,
        *getattr(statement, "handlers", ()),
        getattr(statement, "orelse", None),
        getattr(statement, "finalbody", None),
    ]
    for part in parts:
        if part is not statement and isinstance(part, cst.If):  # elif
            yield from _inner_blocks(part)
        elif isinstance(body := getattr(part, "body", None), cst.IndentedBlock) and body.body:
            yield body


def _needs_fresh(node: cst.CSTNode, row: str, column: str) -> bool:
    stale = False

    class _V(cst.CSTVisitor):
        def visit_AugAssign(self, node: cst.AugAssign) -> None:
            nonlocal stale
            stale |= m.matches(node.target, m.Attribute(value=m.Name(row)))

        def visit_Attribute(self, node: cst.Attribute) -> bool:
            nonlocal stale
            if m.matches(node.value, m.Name(row)):
                stale |= node.attr.value == column
                return False
            return True

        def visit_Name(self, node: cst.Name) -> None:
            nonlocal stale
            stale |= node.value == row

        def visit_Arg(self, node: cst.Arg) -> bool:
            node.value.visit(self)  # not the keyword, which is only a label
            return False

    node.visit(_V())
    return stale


def leaves(statement: cst.If) -> bool:
    """Does this branch always leave the handler (or the loop)?"""
    last = statement.body.body[-1]
    if isinstance(last, cst.SimpleStatementLine):
        last = last.body[-1]
    return statement.orelse is None and isinstance(
        last, (cst.Raise, cst.Return, cst.Continue, cst.Break)
    )


def _bound_names(statements: Sequence[cst.CSTNode]) -> set[str]:
    names: set[str] = set()
    for statement in statements:

        class _V(cst.CSTVisitor):
            def visit_AssignTarget(self, node: cst.AssignTarget) -> None:
                _add_target(node.target, names)

            def visit_AnnAssign(self, node: cst.AnnAssign) -> None:
                _add_target(node.target, names)

            def visit_NamedExpr(self, node: cst.NamedExpr) -> None:
                # `if (item := get(...)).stock < q:` binds `item`. The liveness
                # guard must see this, or a splice that removes the walrus while
                # the name is still used below emits a NameError patch.
                _add_target(node.target, names)

            def visit_For(self, node: cst.For) -> None:
                _add_target(node.target, names)

            def visit_CompFor(self, node: cst.CompFor) -> None:
                _add_target(node.target, names)

            def visit_AsName(self, node: cst.AsName) -> None:
                # `with x() as item:` and `except E as item:` both bind here.
                if isinstance(node.name, cst.Name):
                    names.add(node.name.value)

        statement.visit(_V())
    return names


def _add_target(target: cst.BaseExpression, names: set[str]) -> None:
    """Collect every simple name a binding target introduces, tuples included."""
    if isinstance(target, cst.Name):
        names.add(target.value)
    elif isinstance(target, (cst.Tuple, cst.List)):
        for element in target.elements:
            _add_target(element.value, names)
    elif isinstance(target, cst.StarredElement):
        _add_target(target.value, names)


def _referenced_names(statements: Sequence[cst.CSTNode]) -> set[str]:
    names: set[str] = set()
    for statement in statements:

        class _V(cst.CSTVisitor):
            def visit_Name(self, node: cst.Name) -> None:
                names.add(node.value)

        statement.visit(_V())
    return names


def _assigned_name(statement: cst.CSTNode) -> str | None:
    if not isinstance(statement, cst.SimpleStatementLine):
        return None
    for small in statement.body:
        if isinstance(small, cst.Assign) and small.targets:
            target = small.targets[0].target
            if isinstance(target, cst.Name):
                return target.value
        if isinstance(small, cst.AnnAssign) and isinstance(small.target, cst.Name):
            return small.target.value
    return None


def _branch_body(statement: cst.CSTNode) -> list[str]:
    """The lines inside `if ...:` so the emitted guard can reuse them.

    Dedented as a BLOCK, not stripped line by line: per-line stripping
    flattens a nested compound statement inside the branch into lines that no
    longer parse, and the whole codemod then degrades to "no diff" for a
    handler it could have fixed.
    """
    if not isinstance(statement, cst.If):
        return []
    rendered = cst.Module(body=[]).code_for_node(statement.body)
    lines = [line for line in rendered.splitlines() if line.strip()]
    if not lines:
        return []
    margin = min(len(line) - len(line.lstrip()) for line in lines)
    return [line[margin:] for line in lines]
