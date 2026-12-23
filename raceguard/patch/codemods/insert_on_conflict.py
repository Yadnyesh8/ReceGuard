"""insert_on_conflict: let the unique constraint decide.

The constraint is the actual fix; the code change is secondary. This codemod
always ships with a unique index migration, and the report says plainly that
the diff alone is insufficient. ON CONFLICT against a table with no matching
unique index is not a guard: it is an error at best and a silent no-op at
worst.
"""

from __future__ import annotations

import libcst as cst
import libcst.matchers as m

from .base import (
    Bail,
    StrategyCommand,
    _assigned_name,
    _branch_body,
    _referenced_names,
    leaves,
)

DESCRIPTION = "Make create-if-absent atomic through a unique constraint."


class InsertOnConflictCommand(StrategyCommand):
    DESCRIPTION = DESCRIPTION

    def rewrite(self):
        built_at, name, model, values = self._construction()
        found = self.loaded_names()
        check = self._check({n for _, n in found})
        lookup = [i for i, _ in found] if self.read != check else []
        drop = {self.read, *lookup, check, built_at, self.write}
        for index in range(self.read, self.write):
            if index in drop:
                continue
            if f"{self.session}." in self.code(self.body[index]):
                raise Bail("other database work happens between the lookup and the insert")
            if index > built_at and name in _referenced_names([self.body[index]]):
                raise Bail(f"{name} is changed again before it is inserted")

        keys = [k for k in (self.target.key_columns or [self.target.column]) if k]
        if "**" not in values and not all(f"{k}=" in values for k in keys):
            raise Bail("the inserted row does not set the column that was looked up")
        self.add_import("sqlalchemy.dialects.postgresql", "insert")

        rejection = _branch_body(self.body[check])
        if {n for _, n in found} & _referenced_names([self.body[check].body]):
            # The branch answers with the row that is already there, so look it
            # up again: the one that won is committed by the time this returns.
            again = [line for i in lookup for line in self.code(self._bare(i)).splitlines()]
            rejection = [*again, *rejection]
        branch = "\n".join("    " + line for line in rejection)
        elements = ", ".join(f'"{key}"' for key in keys)
        result = self.result_name(self.write)
        self.notes.append(
            f"this change does NOTHING without the unique index on "
            f"{model}({', '.join(keys)}); the migration ships with the diff "
            f"and the code change alone is not a fix"
        )
        return self.swap(
            self.write,
            drop,
            f"{result} = {self.await_kw}{self.session}.execute(\n"
            f"    insert({model})\n"
            f"    .values({values})\n"
            f"    .on_conflict_do_nothing(index_elements=[{elements}])\n"
            f"    .returning({model})\n"
            f")\n"
            f"{name} = {result}.scalar_one_or_none()\n"
            f"if {name} is None:\n"
            f"    # Another request created this row between the lookup and here.\n"
            f"    # The constraint, not the lookup, is what makes that safe.\n"
            f"{branch}\n",
        )

    def _bare(self, index: int) -> cst.CSTNode:
        return self.body[index].with_changes(leading_lines=[])

    def _construction(self) -> tuple[int, str, str, str]:
        """Where ``Model(...)`` is built, its name, the model, and its values."""
        added = m.extract(
            self.body[self.write],
            m.SimpleStatementLine(
                body=[
                    m.Expr(
                        value=m.Call(
                            func=m.Attribute(attr=m.Name("add")),
                            args=[m.Arg(value=m.SaveMatchedNode(m.DoNotCare(), "row"))],
                        )
                    )
                ]
            ),
        )
        row = added["row"] if added else None
        index, name = self.write, "created"
        if isinstance(row, cst.Name):
            name = row.value
            for index in range(self.write - 1, -1, -1):
                statement = self.body[index]
                if _assigned_name(statement) == name:
                    small = cst.ensure_type(statement, cst.SimpleStatementLine).body[0]
                    row = small.value if isinstance(small, cst.Assign) else None
                    break
        if not (isinstance(row, cst.Call) and isinstance(row.func, cst.Name)):
            raise Bail("the inserted row is not built in this block")
        values = []
        for arg in row.args:
            if arg.keyword is not None:
                values.append(f"{arg.keyword.value}={self.code(arg.value)}")
            elif arg.star == "**":
                values.append(f"**{self.code(arg.value)}")
            else:
                raise Bail("the inserted row is built from positional arguments")
        return index, name, row.func.value, ", ".join(values)

    def _check(self, names: set[str]) -> int:
        """The branch that rejects because the row exists. The opposite branch,
        ``if existing is None: insert``, cannot be turned round safely."""
        check = self.decision if self.decision is not None else self.read
        statement = self.body[check]
        if isinstance(statement, cst.If) and leaves(statement) and check != self.write:
            test = statement.test
            present = m.Comparison(
                comparisons=[m.ComparisonTarget(operator=m.IsNot(), comparator=m.Name("None"))]
            )
            if m.matches(test, present):
                test = cst.ensure_type(test, cst.Comparison).left
            if isinstance(test, cst.Name) and test.value in names:
                return check
            if isinstance(test, (cst.Call, cst.Await)) and check == self.read:
                return check
        raise Bail("the handler does not reject the request when the row exists")
