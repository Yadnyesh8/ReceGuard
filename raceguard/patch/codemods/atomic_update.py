"""atomic_update: push the decision into the WHERE clause.

    item = await session.get(Item, item_id)
    if item.stock < qty:
        raise HTTPException(409, "out of stock")
    item.stock -= qty

becomes

    result = await session.execute(
        update(Item)
        .where(
            Item.id == item.id,
            Item.stock >= qty,
        )
        .values(stock=Item.stock - qty)
    )
    if result.rowcount == 0:
        raise HTTPException(409, "out of stock")

The condition is the handler's own check, negated, and the value is the
handler's own assignment, so the same rewrite covers a counter, a one-time flag
and a column that is claimed once (``if seat.booked_by is not None``). A check
that means something else in SQL is refused, and the row is locked instead.

The database evaluates the comparison under its own row lock, so there is no
window between the check and the write for a second request to enter. No extra
lock is held and no round trip is added, which is why this is preferred
whenever the decision fits in SQL.
"""

from __future__ import annotations

import re

import libcst as cst
import libcst.matchers as m

from .base import (
    Bail,
    RowWrite,
    StrategyCommand,
    _bound_names,
    _branch_body,
    _referenced_names,
    leaves,
)

DESCRIPTION = "Replace a read-decide-write window with one conditional UPDATE."

_OPPOSITE = {
    cst.LessThan: ">=",
    cst.LessThanEqual: ">",
    cst.GreaterThan: "<=",
    cst.GreaterThanEqual: "<",
}


class AtomicUpdateCommand(StrategyCommand):
    DESCRIPTION = DESCRIPTION

    def rewrite(self):
        write, check = self._shape()
        pk = self.primary_key()
        row, column, model = write.row, write.column, self.target.model
        value = self._value(write)
        at = write.index if check is None else check
        drop = {at, write.index}
        if _referenced_names([write.value]) & _bound_names(self.body[at + 1 : write.index]):
            raise Bail("the new value is only computed after the check")

        guard = condition = rejection = ""
        if check is not None:
            statement = cst.ensure_type(self.body[check], cst.If)
            lines = "\n".join("    " + line for line in _branch_body(statement))
            test, absent = _without_none_check(statement.test, row)
            if absent:
                guard = f"if {row} is None:\n{lines}\n"
            condition = f"        {self._allowed(test, write)},\n"

        self.add_import("sqlalchemy", "update")
        name = self.result_name(at) if check is not None else ""
        if check is not None:
            rejection = f"if {name}.rowcount == 0:\n{lines}\n"
            self.notes.append(
                "rowcount 0 now carries the rejection: the comparison happens inside the "
                "UPDATE, so there is no gap between deciding and writing"
            )
        return self.swap(
            at,
            drop,
            f"{guard}{name + ' = ' if name else ''}{self.await_kw}{self.session}.execute(\n"
            f"    update({model})\n"
            f"    .where(\n"
            f"        {model}.{pk} == {row}.{pk},\n"
            f"{condition}"
            f"    )\n"
            f"    .values({column}={value})\n"
            f")\n"
            f"{rejection}{self.refresh(row, column, at, drop)}",
        )

    def _shape(self) -> tuple[RowWrite, int | None]:
        """The assignment to move into the UPDATE, and the check that guards it."""
        rows = {name for _, name in self.loaded_names()}
        everything = self.row_writes()
        writes = [w for w in everything if w.row in rows and w.index > self.read]
        if not writes:
            raise Bail("the new value is not assigned to the loaded row in this block")
        for other in everything:
            if other.row not in rows and self._same_model(other.row):
                raise Bail(
                    f"{writes[0].row} and {other.row} are two rows of {self.target.model} "
                    f"that change together, so one conditional UPDATE is not enough"
                )

        checked = []
        for write in writes:
            stored = m.Attribute(value=m.Name(write.row), attr=m.Name(write.column))
            checks = []
            for index in range(self.read + 1, write.index):
                statement = self.body[index]
                if not m.findall(statement, stored):
                    continue
                if not isinstance(statement, cst.If) or not leaves(statement):
                    raise Bail(f"{write.row}.{write.column} is used between the read and the write")
                checks.append(index)
            if len(checks) > 1:
                raise Bail(f"{write.row}.{write.column} is checked more than once")
            if checks:
                checked.append((write, checks[0]))
        if checked:
            write, check = next((c for c in checked if c[0].index == self.write), checked[0])
        else:
            write, check = next((w for w in writes if w.index == self.write), writes[0]), None
            if not write.op and write.row not in _referenced_names([write.value]):
                raise Bail(f"no check on {write.row}.{write.column} can move into the UPDATE")
        if sum((w.row, w.column) == (write.row, write.column) for w in writes) > 1:
            raise Bail(f"{write.row}.{write.column} is written more than once")
        return write, check

    def _same_model(self, row: str) -> bool:
        return any(
            row in _bound_names([s]) and re.search(rf"\b{self.target.model}\b", self.code(s))
            for s in self.body
        )

    # -- Python to SQL -------------------------------------------------------

    def _value(self, write: RowWrite) -> str:
        value = self._sql(write.value, write.row)
        if not write.op:
            return value
        if isinstance(write.value, (cst.BinaryOperation, cst.IfExp, cst.BooleanOperation)):
            value = f"({value})"
        return f"{self.target.model}.{write.column} {write.op} {value}"

    def _sql(self, node: cst.BaseExpression, row: str) -> str:
        """``node`` with ``row.x`` read inside the UPDATE as ``Model.x``."""
        if m.findall(node, m.Await() | m.NamedExpr() | m.Yield()):
            raise Bail("the check or the new value awaits something, which SQL cannot do")
        if row not in _referenced_names([node]):
            return self.code(node)
        if isinstance(node, cst.Attribute) and m.matches(node.value, m.Name(row)):
            if node.attr.value in self.target.computed:
                raise Bail(f"{row}.{node.attr.value} is computed in Python, not a column")
            return f"{self.target.model}.{node.attr.value}"
        if isinstance(node, cst.BinaryOperation) and isinstance(
            node.operator, (cst.Add, cst.Subtract, cst.Multiply)
        ):
            sides = []
            for side in (node.left, node.right):
                text = self._sql(side, row)
                nested = isinstance(side, cst.BinaryOperation) and row in _referenced_names([side])
                sides.append(f"({text})" if nested and not text.startswith("(") else text)
            return f"{sides[0]} {self.code(node.operator)} {sides[1]}"
        raise Bail(f"{self.code(node)} cannot be evaluated inside an UPDATE")

    def _allowed(self, test: cst.BaseExpression, write: RowWrite) -> str:
        """The SQL for "not rejected", given the test that rejects."""
        row = write.row
        flag, wanted = test, "False"
        if isinstance(test, cst.UnaryOperation) and isinstance(test.operator, cst.Not):
            flag, wanted = test.expression, "True"
        if isinstance(flag, cst.Attribute):
            if self.code(write.value) not in ("True", "False") or write.op:
                raise Bail(f"{self.code(test)} tests a value for truth, which SQL does differently")
            return f"{self._sql(flag, row)}.is_({wanted})"
        if not isinstance(test, cst.Comparison) or len(test.comparisons) != 1:
            raise Bail(f"the check `{self.code(test)}` does not fit in a WHERE clause")

        operator, right = test.comparisons[0].operator, test.comparisons[0].comparator
        left = self._sql(test.left, row)
        if type(operator) in _OPPOSITE:
            return f"{left} {_OPPOSITE[type(operator)]} {self._sql(right, row)}"
        if row not in _referenced_names([test.left]):
            raise Bail(f"the check `{self.code(test)}` does not fit in a WHERE clause")
        constant = self.code(right) in ("None", "True", "False")
        if isinstance(operator, cst.Is) and constant:
            return f"{left}.is_not({self.code(right)})"
        if isinstance(operator, cst.IsNot) and constant:
            return f"{left}.is_({self.code(right)})"
        if isinstance(operator, cst.NotEqual):
            return f"{left} == {self._sql(right, row)}"
        if isinstance(operator, cst.Equal):
            # Unlike `!=`, this also accepts a row where the column is NULL,
            # which is what the Python comparison did.
            return f"{left}.is_distinct_from({self._sql(right, row)})"
        raise Bail(f"the check `{self.code(test)}` does not fit in a WHERE clause")


def _without_none_check(test: cst.BaseExpression, row: str) -> tuple[cst.BaseExpression, bool]:
    """``row is None or X`` and ``not row or X`` give (X, True)."""
    if isinstance(test, cst.BooleanOperation) and isinstance(test.operator, cst.Or):
        missing = m.Comparison(
            left=m.Name(row),
            comparisons=[m.ComparisonTarget(operator=m.Is(), comparator=m.Name("None"))],
        ) | m.UnaryOperation(operator=m.Not(), expression=m.Name(row))
        if m.matches(test.left, missing):
            return test.right, True
    return test, False
