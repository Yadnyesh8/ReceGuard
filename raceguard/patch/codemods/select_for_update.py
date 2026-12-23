"""select_for_update: take the row lock, keep the decision in Python.

Used when the decision involves logic the database cannot evaluate, so it
cannot move into a WHERE clause. The handler's own read is kept and only gains
the lock:

    item = await session.get(Item, item_id, with_for_update=True)
    item = await session.scalar(select(Item).where(...).with_for_update())

When the handler loads several rows of one table, they are all locked first, in
primary key order. Locking rows in inconsistent order across handlers trades a
race for a deadlock, and a deadlock is the worse bug: it fails under exactly the
load the fix was meant to survive.
"""

from __future__ import annotations

import re

import libcst as cst
import libcst.matchers as m

from .base import Bail, StrategyCommand, _assigned_name, _bound_names, _referenced_names

DESCRIPTION = "Take a row lock on the read so the window cannot be entered."

_BUILDERS = {
    "where", "filter", "filter_by", "join", "outerjoin", "options", "order_by",
    "limit", "offset", "select_from", "execution_options",
}  # fmt: skip
_NOT_ROWS = re.compile(
    r"\bfunc\.|\btext\(|\.(?:count|exists|distinct|group_by|having|union)\(|\bexists\("
)


class SelectForUpdateCommand(StrategyCommand):
    DESCRIPTION = DESCRIPTION

    def rewrite(self):
        index = self._read_index()
        read = self.body[index]
        source = self.code(read)
        between = "\n".join(self.code(s) for s in self.body[self.read + 1 : self.write])
        if "with_for_update" in source:
            raise Bail("the read already takes a row lock")
        if re.search(r"\.(?:commit|rollback)\(", between):
            raise Bail("a commit between the read and the write would release a row lock")

        ordered = self._lock_all()
        if ordered is not None:
            return ordered

        call = self._query(read) or self._query_anywhere(read)
        if call is None or _NOT_ROWS.search(source):
            raise Bail("the read is not a query for one row that could be locked")
        if m.matches(call, m.Call(func=m.Attribute(attr=m.Name("get")))):
            locked = call.with_changes(
                args=[
                    *(a.with_changes(comma=cst.MaybeSentinel.DEFAULT) for a in call.args),
                    cst.Arg(
                        keyword=cst.Name("with_for_update"),
                        value=cst.Name("True"),
                        equal=cst.AssignEqual(
                            whitespace_before=cst.SimpleWhitespace(""),
                            whitespace_after=cst.SimpleWhitespace(""),
                        ),
                    ),
                ]
            )
        else:
            only = re.search(r"\.(?:join|outerjoin|options)\(", source)
            of = f"of={self.target.model}" if only else ""
            locked = _lock_query(call, of)
        self._explain()
        body = list(self.body)
        body[index] = read.deep_replace(call, locked)
        return body

    def _explain(self) -> None:
        self.notes.append(
            "the decision and the write must stay inside this same transaction; the "
            "lock is released at COMMIT and protects nothing after it"
        )
        self.notes.append("SQLite has no row locks and ignores FOR UPDATE")

    def _read_index(self) -> int:
        """The statement holding the query: the read, or the earlier line it unwraps
        (``result = session.execute(select(...))``, ``item = result.scalar_one()``)."""
        if self._query(self.body[self.read]) is None:
            used = _referenced_names([self.body[self.read]])
            for index in range(self.read - 1, -1, -1):
                name = _assigned_name(self.body[index])
                if name in used and self._query_anywhere(self.body[index]) is not None:
                    return index
        return self.read

    def _query(self, statement: cst.CSTNode) -> cst.Call | None:
        """The outermost ``x.get(Model, key)``, ``select(...)...`` or ``x.query(...)...``."""
        found: list[cst.Call] = []
        line = self.target.read_line
        command = self

        class _V(cst.CSTVisitor):
            def visit_Call(self, node: cst.Call) -> bool:
                start, end = command.span(node)
                wanted = start <= line <= end or start >= line
                if not found and wanted and (_is_builder(node) or _is_get(node)):
                    found.append(node)
                return not found

        statement.visit(_V())
        return found[0] if found else None

    def _lock_all(self) -> list[cst.BaseStatement] | None:
        """One ordered lock when this block loads several rows of the model by key."""
        model, pk = self.target.model, self.target.pk
        if pk is None:
            return None
        reads: list[tuple[int, str]] = []
        for index, statement in enumerate(self.body):
            if _assigned_name(statement) is None or index >= self.write:
                continue
            call = self._query_anywhere(statement)
            key = self._key(call, model, pk) if call is not None else None
            if key is not None:
                reads.append((index, self.code(key)))
        keys = list(dict.fromkeys(key for _, key in reads))
        if len(keys) < 2 or self.read not in [index for index, _ in reads]:
            return None
        first = reads[0][0]
        wanted = _referenced_names([cst.parse_expression(key) for key in keys])
        if wanted & _bound_names(self.body[first : reads[-1][0] + 1]):
            return None
        self.add_import("sqlalchemy", "select")
        self._explain()
        self.notes.append(
            f"every {model} row is locked up front, in {model}.{pk} order. Locking in a "
            f"consistent order in every handler is what keeps this from becoming a deadlock."
        )
        return self.swap(
            first,
            (),
            f"# Lock every row first, always in the same order, so that two requests\n"
            f"# touching them the other way round cannot deadlock.\n"
            f"{self.await_kw}{self.session}.execute(\n"
            f"    select({model}.{pk})\n"
            f"    .where({model}.{pk}.in_([{', '.join(keys)}]))\n"
            f"    .order_by({model}.{pk})\n"
            f"    .with_for_update()\n"
            f")\n",
        )

    def _query_anywhere(self, statement: cst.CSTNode) -> cst.Call | None:
        calls = [c for c in m.findall(statement, m.Call()) if isinstance(c, cst.Call)]
        return next((c for c in calls if _is_get(c) or _is_builder(c)), None)

    @staticmethod
    def _key(call: cst.Call, model: str, pk: str) -> cst.BaseExpression | None:
        if _is_get(call):
            return call.args[1].value if m.matches(call.args[0].value, m.Name(model)) else None
        if not (
            m.matches(call.func, m.Attribute(attr=m.Name("where") | m.Name("filter")))
            and len(call.args) == 1
            and isinstance(call.func, cst.Attribute)
            and isinstance(call.func.value, cst.Call)
            and call.func.value.args
            and m.matches(call.func.value.args[0].value, m.Name(model))
        ):
            return None
        test = call.args[0].value
        column = m.Attribute(value=m.Name(model), attr=m.Name(pk))
        if m.matches(
            test,
            m.Comparison(left=column, comparisons=[m.ComparisonTarget(operator=m.Equal())]),
        ):
            return cst.ensure_type(test, cst.Comparison).comparisons[0].comparator
        return None


def _lock_query(call: cst.Call, of: str) -> cst.Call:
    lock = cst.ensure_type(cst.parse_expression(f"q.with_for_update({of})"), cst.Call)
    return lock.with_changes(
        func=cst.ensure_type(lock.func, cst.Attribute).with_changes(value=call)
    )


def _is_get(call: cst.Call) -> bool:
    """``session.get(Model, key)``, and not ``payload.get("name", default)``."""
    return (
        m.matches(call.func, m.Attribute(attr=m.Name("get")))
        and len(call.args) >= 2
        and m.matches(call.args[0].value, m.Name(m.MatchIfTrue(lambda n: n[:1].isupper())))
    )


def _is_builder(call: cst.Call) -> bool:
    func = call.func
    if m.matches(func, m.Name("select") | m.Attribute(attr=m.Name("query") | m.Name("select"))):
        return True
    return (
        isinstance(func, cst.Attribute)
        and func.attr.value in _BUILDERS
        and isinstance(func.value, cst.Call)
        and _is_builder(func.value)
    )
