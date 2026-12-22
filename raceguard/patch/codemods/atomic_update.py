"""atomic_update: push the decision into the WHERE clause.

A threshold that is decremented:

    item = await session.get(Item, item_id)
    if item.stock < qty:
        raise HTTPException(409, "out of stock")
    item.stock -= qty

becomes

    result = await session.execute(
        update(Item)
        .where(Item.id == item_id, Item.stock >= qty)
        .values(stock=Item.stock - qty)
    )
    if result.rowcount == 0:
        raise HTTPException(409, "out of stock")

A one-time flag that is set:

    if gift.redeemed:
        raise HTTPException(409, "already used")
    session.add(StoreCredit(...))
    gift.redeemed = True

becomes

    result = await session.execute(
        update(GiftCode)
        .where(GiftCode.id == gift.id, GiftCode.redeemed.is_(False))
        .values(redeemed=True)
    )
    if result.rowcount == 0:
        raise HTTPException(409, "already used")
    session.add(StoreCredit(...))

Only the check and the write are replaced. Anything between them, such as a
ledger row, is kept: dropping it would change what the handler records.

The database evaluates the comparison under its own row lock, so there is no
window between the check and the write for a second request to enter. No extra
lock is held and no round trip is added, which is why this is preferred
whenever the decision fits in SQL.
"""

from __future__ import annotations

import libcst as cst

from .base import StrategyCommand, _branch_body

DESCRIPTION = "Replace a read-decide-write window with one conditional UPDATE."


class AtomicUpdateCommand(StrategyCommand):
    DESCRIPTION = DESCRIPTION

    def leave_FunctionDef(self, original, updated):
        if original.name.value != self.target.handler or self.changed:
            return super().leave_FunctionDef(original, updated)

        located = self.located
        if located.read is None or located.write is None:
            self.bail("could not locate both the read and the write in this handler")
            return super().leave_FunctionDef(original, updated)

        flag = self._flag_shape(original)
        if flag is not None:
            updated = self._rewrite_flag(updated, *flag)
            return super().leave_FunctionDef(original, updated)

        target = self.target
        if not target.resolved_key:
            self.bail(
                "the primary key expression could not be recovered from the "
                "handler, so the WHERE clause would name something undefined"
            )
            return super().leave_FunctionDef(original, updated)
        self.add_import("sqlalchemy", "update")

        # Keep the original read in place. It is harmless before the atomic
        # UPDATE, and deleting it would leave the handler's response referring
        # to a name that no longer exists.
        at = located.decision if located.decision is not None else located.write
        drop = {at, located.write}
        rejection = self.rejection_or_default(409, "conflict")
        replacement = self.parse_statements(
            f"result = {self.await_kw}{target.session}.execute(\n"
            f"    update({target.model})\n"
            f"    .where(\n"
            f"        {target.model}.{target.pk} == {target.pk_value},\n"
            f"        {target.model}.{target.column} >= {target.amount},\n"
            f"    )\n"
            f"    .values({target.column}={target.model}.{target.column} - {target.amount})\n"
            f")\n"
            f"if result.rowcount == 0:\n"
            f"{rejection}\n" + self._refresh(updated, located.read_target, max(drop))
        )
        self.notes.append(
            "rowcount 0 now carries the rejection: the comparison happens inside the "
            "UPDATE, so there is no gap between deciding and writing"
        )
        updated = self.replace_and_drop(updated, replacement, at=at, drop=drop)
        return super().leave_FunctionDef(original, updated)

    # -- the one-time flag ------------------------------------------------

    def _flag_shape(self, node: cst.FunctionDef) -> tuple[int, str, str, int, str] | None:
        """``if row.flag:`` followed later by ``row.flag = True``.

        Searched from the read onwards rather than at the reported decision
        line, because that line is often the ``if row is None`` guard just
        before the real check. Returns (index of the check, column, value the
        check rejects, index of the assignment, value written), or None.
        """
        located = self.located
        row = located.read_target
        if row is None or located.read is None:
            return None
        body = list(node.body.body)
        for check in range(located.read + 1, len(body)):
            statement = body[check]
            if not isinstance(statement, cst.If):
                continue
            test, rejects = statement.test, "True"
            if isinstance(test, cst.UnaryOperation) and isinstance(test.operator, cst.Not):
                test, rejects = test.expression, "False"
            if not (
                isinstance(test, cst.Attribute)
                and isinstance(test.value, cst.Name)
                and test.value.value == row
            ):
                continue
            column = test.attr.value
            for index in range(check + 1, len(body)):
                written = _flag_assignment(body[index], row, column)
                if written is not None:
                    return check, column, rejects, index, written
        return None

    def _rewrite_flag(
        self, updated, check: int, column: str, rejects: str, assignment: int, written: str
    ):
        target, located = self.target, self.located
        row = located.read_target
        assert row is not None
        self.add_import("sqlalchemy", "update")
        allowed = "False" if rejects == "True" else "True"
        if located.decision != check:
            # The reported decision was another branch; reuse the flag check's own.
            located.rejection = _branch_body(list(updated.body.body)[check])
        rejection = self.rejection_or_default(409, "conflict")
        replacement = self.parse_statements(
            f"result = {self.await_kw}{target.session}.execute(\n"
            f"    update({target.model})\n"
            f"    .where(\n"
            f"        {target.model}.{target.pk} == {row}.{target.pk},\n"
            f"        {target.model}.{column}.is_({allowed}),\n"
            f"    )\n"
            f"    .values({column}={written})\n"
            f")\n"
            f"if result.rowcount == 0:\n"
            f"{rejection}\n" + self._refresh(updated, row, assignment)
        )
        self.notes.append(
            f"the check on {row}.{column} and the write that sets it now happen in one "
            f"UPDATE, so only one request can flip it; rowcount 0 means another "
            f"request got there first"
        )
        self.notes.append("statements between the check and the write are kept as they were")
        return self.replace_and_drop(updated, replacement, at=check, drop={check, assignment})

    def _refresh(self, updated, name: str | None, after: int) -> str:
        if not name or not self.name_used_after(updated, name, after + 1):
            return ""
        self.notes.append(
            f"{name} was read before the UPDATE and is stale afterwards; a "
            f"refresh is emitted so later code sees the committed value"
        )
        return (
            f"# The row changed inside the UPDATE above, so the copy read\n"
            f"# earlier is stale; refresh it before using it again.\n"
            f"{self.await_kw}{self.target.session}.refresh({name})\n"
        )


def _flag_assignment(statement: cst.CSTNode, row: str, column: str) -> str | None:
    """``row.column = True`` (or False) as a whole statement; the value, else None."""
    if not isinstance(statement, cst.SimpleStatementLine) or len(statement.body) != 1:
        return None
    assign = statement.body[0]
    if not isinstance(assign, cst.Assign) or len(assign.targets) != 1:
        return None
    target = assign.targets[0].target
    if not (
        isinstance(target, cst.Attribute)
        and isinstance(target.value, cst.Name)
        and target.value.value == row
        and target.attr.value == column
    ):
        return None
    value = assign.value
    if isinstance(value, cst.Name) and value.value in ("True", "False"):
        return value.value
    return None
