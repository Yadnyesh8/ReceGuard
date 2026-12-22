"""Pass 2: site classification.

A matcher table maps call shapes to roles. Kept as data, not code, so adding a
pattern is a table entry rather than a new branch in a growing if-chain.

``execute`` is deliberately ambiguous and is narrowed by inspecting its
argument: a ``select(...)`` makes it a read, ``update(...)``/``insert(...)``
makes it a write, and ``text("...")`` gets a cheap SQL keyword sniff on the
literal. Anything dynamic (``text(build_query())``) drops the finding to low
confidence with the explanation "SQL constructed at runtime, not analysable".
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

import libcst as cst
import libcst.matchers as m


class Role(StrEnum):
    read = "read"
    write = "write"
    guard = "guard"
    unknown = "unknown"


# --------------------------------------------------------------------------
# The tables. Order matters only for readability; classification is by lookup.
# --------------------------------------------------------------------------

READ_METHODS = (
    "get",
    "scalar",
    "scalar_one",
    "scalar_one_or_none",
    "scalars",
    "first",
    "one",
    "one_or_none",
    "all",
    "fetchone",
    "fetchall",
    "count",
)

READ_MATCHERS = [m.Call(func=m.Attribute(attr=m.Name(name))) for name in READ_METHODS]

WRITE_METHODS = ("add", "add_all", "delete", "merge", "bulk_save_objects")

WRITE_MATCHERS = [m.Call(func=m.Attribute(attr=m.Name(name))) for name in WRITE_METHODS]

AMBIGUOUS_METHODS = (
    "execute",
    "exec_driver_sql",
    "scalar",
    "scalars",
    "scalar_one",
    "scalar_one_or_none",
    "stream",
    "stream_scalars",
)

# SQLAlchemy construct names that decide what an ``execute`` actually is.
_READ_CONSTRUCTS = frozenset({"select", "exists", "union", "union_all"})
# ``from sqlalchemy.dialects.postgresql import insert as pg_insert`` is how
# everybody spells it, because plain ``insert`` is usually already imported.
_WRITE_CONSTRUCTS = frozenset(
    {"update", "insert", "delete", "upsert", "pg_insert", "postgresql_insert", "sqlite_insert"}
)

_LEADING_KEYWORD_RE = re.compile(r"^\(?\s*(\w+)", re.IGNORECASE)
_SQL_WRITE_RE = re.compile(r"\b(update|insert|delete|merge|truncate)\b", re.IGNORECASE)
_SQL_READ_RE = re.compile(r"\bselect\b", re.IGNORECASE)
_SQL_SHAPE_RE = re.compile(
    r"^\s*(select\b.+\bfrom|update\b.+\bset|insert\s+into|delete\s+from|merge\s+into|with\b.+\bas)\b",
    re.IGNORECASE | re.DOTALL,
)
_AGGREGATES = frozenset({"count", "sum", "avg", "min", "max", "total"})
_FOR_UPDATE_RE = re.compile(r"\bfor\s+update\b", re.IGNORECASE)
_ADVISORY_RE = re.compile(r"pg_advisory(_xact)?_lock", re.IGNORECASE)
_ON_CONFLICT_RE = re.compile(r"\bon\s+conflict\b", re.IGNORECASE)
_SET_ISOLATION_RE = re.compile(
    r"\bisolation\s+level\s+(serializable|repeatable\s+read)", re.IGNORECASE
)
_RAW_UPDATE_RE = re.compile(
    r"^\s*update\s+\S+\s+(?:as\s+\w+\s+)?set\s+(?P<set>.*?)"
    r"(?:\s+where\s+(?P<where>.*?))?(?:\s+returning\b.*)?;?\s*$",
    re.IGNORECASE | re.DOTALL,
)


@dataclass
class Site:
    """One classified call inside a handler body."""

    role: Role
    node: cst.CSTNode
    line: int
    end_line: int
    method: str = ""
    receiver: str = ""  # "session" in session.execute(...)
    models: list[str] = field(default_factory=list)  # ORM class names touched
    columns: list[str] = field(default_factory=list)
    guards: set[str] = field(default_factory=set)  # guard names found on this site
    dynamic_sql: bool = False
    raw_sql: str | None = None
    construct: str | None = None  # "select" | "update" | "insert" | ...
    target_name: str | None = None  # for writes: the name being written
    selected: set[str] = field(default_factory=set)  # select(Item.stock): bare columns
    aggregate: bool = False  # COUNT, SUM and the like: the answer spans rows
    # Visit order, not file order. A helper defined above the handler holds a
    # write whose LINE precedes the read but whose EXECUTION follows it, so
    # every ordering check in the rules uses seq and never line.
    seq: tuple = ()


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def dotted(node: cst.BaseExpression) -> str:
    if isinstance(node, cst.Name):
        return node.value
    if isinstance(node, cst.Attribute):
        base = dotted(node.value)
        return f"{base}.{node.attr.value}" if base else node.attr.value
    if isinstance(node, cst.Call):
        return dotted(node.func)
    if isinstance(node, cst.Subscript):
        return dotted(node.value)
    return ""


def string_literal(node: cst.BaseExpression) -> str | None:
    if isinstance(node, cst.SimpleString):
        value = node.evaluated_value
        return value if isinstance(value, str) else None
    if isinstance(node, cst.ConcatenatedString):
        left, right = string_literal(node.left), string_literal(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _is_dynamic_string(node: cst.BaseExpression) -> bool:
    """True for f-strings, concatenation with a name, .format(), % formatting."""
    if isinstance(node, cst.FormattedString):
        return True
    if isinstance(node, cst.BinaryOperation):
        return True
    if isinstance(node, cst.Call):
        func = node.func
        if isinstance(func, cst.Attribute) and func.attr.value in {"format", "join"}:
            return True
        return True  # text(build_query())
    if isinstance(node, cst.Name):
        return True
    return False


def collect_calls(node: cst.CSTNode) -> list[cst.Call]:
    found: list[cst.Call] = []

    class _V(cst.CSTVisitor):
        def visit_Call(self, call: cst.Call) -> None:
            found.append(call)

    node.visit(_V())
    return found


def chain_attrs(node: cst.BaseExpression) -> list[str]:
    """Every name in a call chain, base last: select(X).where().first() ->
    ['first', 'where', 'select'].

    The base name matters: it is what distinguishes ``select(...)`` from
    ``update(...)`` once the chain has been decorated with ``.where()``.
    """
    names: list[str] = []
    current: cst.BaseExpression | None = node
    while current is not None:
        if isinstance(current, cst.Call):
            current = current.func
        elif isinstance(current, cst.Attribute):
            names.append(current.attr.value)
            current = current.value
        elif isinstance(current, cst.Name):
            names.append(current.value)
            break
        else:
            break
    return names


def model_names(node: cst.CSTNode) -> list[str]:
    """ORM class names referenced under a node: select(Item) -> ['Item'].

    A model is heuristically an unqualified Name in CapWords that is not a
    known SQLAlchemy construct. Reflection later maps it to a real table.
    """
    names: list[str] = []

    class _V(cst.CSTVisitor):
        def visit_Name(self, name: cst.Name) -> None:
            value = name.value
            if value and value[0].isupper() and value not in _KNOWN_NON_MODELS:
                if value not in names:
                    names.append(value)

    node.visit(_V())
    return names


_KNOWN_NON_MODELS = frozenset(
    {
        "None",
        "True",
        "False",
        "HTTPException",
        "JSONResponse",
        "Response",
        "Depends",
        "Session",
        "AsyncSession",
        "Decimal",
        "UUID",
        "Any",
        "Optional",
        "List",
        "Dict",
        "IntegrityError",
        "SerializationFailure",
        "OperationalError",
        "DBAPIError",
        "Request",
        "BackgroundTasks",
        "Header",
        "Body",
        "Query",
        "Path",
    }
)


def column_names(node: cst.CSTNode) -> list[str]:
    """Attribute names read off a model: Item.stock -> ['stock']."""
    cols: list[str] = []

    class _V(cst.CSTVisitor):
        def visit_Attribute(self, attr: cst.Attribute) -> None:
            if isinstance(attr.value, cst.Name) and attr.value.value[:1].isupper():
                if attr.attr.value not in cols:
                    cols.append(attr.attr.value)

    node.visit(_V())
    return cols


# --------------------------------------------------------------------------
# Guard recognition, section 6.2 table
# --------------------------------------------------------------------------

GUARD_WITH_FOR_UPDATE = "with_for_update"
GUARD_ATOMIC_EXPRESSION = "atomic_expression"
GUARD_ON_CONFLICT = "on_conflict"
GUARD_RAW_FOR_UPDATE = "raw_for_update"
GUARD_ADVISORY_LOCK = "advisory_lock"
GUARD_UNIQUE_CONSTRAINT = "unique_constraint"
GUARD_SERIALIZABLE = "serializable"
GUARD_RETRY_WRAPPER = "retry_wrapper"
GUARD_REPEATABLE_READ = "repeatable_read"
GUARD_VERSION_CHECK = "version_check"
GUARD_CONDITIONAL_UPDATE = "conditional_update"
GUARD_LOCK = "lock"

ROW_LOCKS = frozenset({GUARD_WITH_FOR_UPDATE, GUARD_RAW_FOR_UPDATE})

FULL_GUARDS = frozenset(
    {
        GUARD_WITH_FOR_UPDATE,
        GUARD_ATOMIC_EXPRESSION,
        GUARD_CONDITIONAL_UPDATE,
        GUARD_ON_CONFLICT,
        GUARD_RAW_FOR_UPDATE,
        GUARD_ADVISORY_LOCK,
        GUARD_UNIQUE_CONSTRAINT,
        GUARD_VERSION_CHECK,
    }
)

_VERSION_COLUMNS = frozenset(
    {"version", "version_id", "updated_at", "etag", "revision", "lock_version"}
)


def guards_on_call(call: cst.Call) -> set[str]:
    """Every guard visible on this call and its argument tree."""
    found: set[str] = set()
    attrs = set(chain_attrs(call))

    if "with_for_update" in attrs:
        found.add(GUARD_WITH_FOR_UPDATE)
    if attrs & {"on_conflict_do_nothing", "on_conflict_do_update"}:
        found.add(GUARD_ON_CONFLICT)

    for inner in collect_calls(call):
        name = dotted(inner.func)
        tail = name.rsplit(".", 1)[-1]
        # session.get(Item, id, with_for_update=True), session.refresh(...)
        for arg in inner.args:
            if arg.keyword is not None and arg.keyword.value == "with_for_update":
                if not (isinstance(arg.value, cst.Name) and arg.value.value in {"False", "None"}):
                    found.add(GUARD_WITH_FOR_UPDATE)
        if tail == "with_for_update":
            found.add(GUARD_WITH_FOR_UPDATE)
        if tail in {"on_conflict_do_nothing", "on_conflict_do_update"}:
            found.add(GUARD_ON_CONFLICT)
        if tail in {"text", "exec_driver_sql"} and inner.args:
            literal = string_literal(inner.args[0].value)
            if literal:
                if _FOR_UPDATE_RE.search(literal):
                    found.add(GUARD_RAW_FOR_UPDATE)
                if _ADVISORY_RE.search(literal):
                    found.add(GUARD_ADVISORY_LOCK)
                if _ON_CONFLICT_RE.search(literal):
                    found.add(GUARD_ON_CONFLICT)
        if tail in {"pg_advisory_xact_lock", "pg_advisory_lock"}:
            found.add(GUARD_ADVISORY_LOCK)
        if tail == "func" or name.startswith("func."):
            if _ADVISORY_RE.search(name):
                found.add(GUARD_ADVISORY_LOCK)

    # func.pg_advisory_xact_lock(...) shows as an Attribute chain
    chain = dotted(call.func)
    if _ADVISORY_RE.search(chain):
        found.add(GUARD_ADVISORY_LOCK)

    isolation = isolation_level(call)
    if isolation:
        found.add(isolation)
    return found


def _calls_named(call: cst.Call, names: set[str]) -> list[cst.Call]:
    return [
        inner
        for inner in collect_calls(call)
        if isinstance(inner.func, cst.Attribute) and inner.func.attr.value in names
    ]


def _raw_update(call: cst.Call) -> re.Match[str] | None:
    for inner in collect_calls(call):
        if inner.args and dotted(inner.func).rsplit(".", 1)[-1] in {"text", "exec_driver_sql"}:
            match = _RAW_UPDATE_RE.match(string_literal(inner.args[0].value) or "")
            if match:
                return match
    return None


def assignments(call: cst.Call) -> dict[str, cst.BaseExpression]:
    """What an UPDATE sets: ``.values(stock=...)``, ``.values({...})`` and the
    legacy ``query.update({...})``, as column name -> expression."""
    out: dict[str, cst.BaseExpression] = {}
    for inner in _calls_named(call, {"values", "update"}):
        for arg in inner.args:
            if arg.keyword is not None:
                out[arg.keyword.value] = arg.value
            elif isinstance(arg.value, cst.Dict):
                for element in arg.value.elements:
                    if isinstance(element, cst.DictElement):
                        name = string_literal(element.key) or dotted(element.key).rsplit(".", 1)[-1]
                        out[name] = element.value
    out.pop("synchronize_session", None)
    return out


def atomic_columns(call: cst.Call) -> set[str]:
    """Columns the database computes from their own current value:
    ``stock=Item.stock - qty``, ``SET stock = stock - :qty``."""
    found = {name for name, value in assignments(call).items() if name in column_names(value)}
    raw = _raw_update(call)
    for part in raw.group("set").split(",") if raw else []:
        name, _, value = part.partition("=")
        name = name.strip().lower()
        if re.search(rf"\b{re.escape(name)}\b", value.lower()):
            found.add(name)
    return found


def set_columns(call: cst.Call) -> set[str]:
    raw = _raw_update(call)
    parts = raw.group("set").split(",") if raw else []
    return set(assignments(call)) | {p.partition("=")[0].strip().lower() for p in parts if "=" in p}


def conditions(call: cst.Call) -> list[tuple[str, cst.BaseExpression | None]]:
    """(column, value it must equal or None) for every WHERE term.

    The value is only filled for ``==``: that is the form that pins a row to
    what was read earlier, which is what optimistic concurrency is.
    """
    out: list[tuple[str, cst.BaseExpression | None]] = []
    for inner in _calls_named(call, {"where", "filter", "filter_by"}):
        for arg in inner.args:
            if arg.keyword is not None:
                out.append((arg.keyword.value, arg.value))
                continue
            value = arg.value
            if isinstance(value, cst.Comparison) and len(value.comparisons) == 1:
                target = value.comparisons[0]
                left = column_names(value.left)
                if len(left) == 1 and isinstance(target.operator, cst.Equal):
                    out.append((left[0], target.comparator))
                    continue
            out += [(column, None) for column in column_names(value)]
    raw = _raw_update(call)
    if raw and raw.group("where"):
        out += [
            (w.lower(), None) for w in re.findall(r"(?<![:\w])[A-Za-z_]\w*", raw.group("where"))
        ]
    return out


def is_version_column(name: str) -> bool:
    return name in _VERSION_COLUMNS


# -- explicit locks ---------------------------------------------------------

_LOCK_TOKENS = frozenset({"lock", "locks", "rlock", "mutex", "mutexes", "semaphore", "sem"})
_NOT_LOCKS = frozenset({"block", "clock", "unlock", "deadlock"})
_LOCK_CONSTRUCTORS = frozenset({"Lock", "RLock", "Semaphore", "BoundedSemaphore", "Condition"})


def names_a_lock(expr: cst.BaseExpression) -> bool:
    """``LOCK``, ``self._stock_lock``, ``locks[item_id]``, ``redis.lock(key)``."""
    if fresh_lock(expr):
        return False
    for word in re.findall(r"[A-Za-z]+", _words(dotted(expr))):
        word = word.lower()
        if word in _LOCK_TOKENS or (word.endswith("lock") and word not in _NOT_LOCKS):
            return True
    return False


def fresh_lock(expr: cst.BaseExpression) -> bool:
    """``asyncio.Lock()``: a new object, so whoever holds it excludes nobody.

    With arguments it is a distributed lock (``Lock(redis, "stock")``), which
    is shared by name.
    """
    return (
        isinstance(expr, cst.Call)
        and dotted(expr.func).rsplit(".", 1)[-1] in _LOCK_CONSTRUCTORS
        and (not expr.args or "emaphore" in dotted(expr.func))
    )


def admits_several(expr: cst.BaseExpression | None) -> bool:
    """``Semaphore(10)`` lets ten requests in, which is no lock at all."""
    return (
        isinstance(expr, cst.Call)
        and dotted(expr.func).endswith("Semaphore")
        and bool(expr.args)
        and isinstance(expr.args[0].value, cst.Integer)
        and expr.args[0].value.value != "1"
    )


def _words(name: str) -> str:
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------


def classify_call(call: cst.Call, line: int, end_line: int) -> Site:
    func = call.func
    method = func.attr.value if isinstance(func, cst.Attribute) else dotted(func)
    receiver = ""
    if isinstance(func, cst.Attribute):
        receiver = dotted(func.value)

    site = Site(
        role=Role.unknown,
        node=call,
        line=line,
        end_line=end_line,
        method=method,
        receiver=receiver,
    )
    site.guards = guards_on_call(call)

    # Bare construct calls (select/update/insert) reached through a chain such
    # as `session.execute(update(...))` are handled by the argument inspection
    # below; a chain terminating in .first()/.one() is a read.
    chain = chain_attrs(call)

    if method in AMBIGUOUS_METHODS:
        _narrow_ambiguous(call, site)
        if site.role is not Role.unknown:
            _annotate(call, site)
            return site

    if method in WRITE_METHODS:
        site.role = Role.write
        site.construct = "orm_" + method
        _annotate(call, site)
        return site

    if _is_read(method, chain, call) and not _unwraps_write(call):
        # A chain like session.query(Item).with_for_update().first() is a read
        # that already carries its guard.
        if any(name in _WRITE_CONSTRUCTS for name in chain):
            site.role = Role.write
        else:
            site.role = Role.read
        site.construct = "select"
        _annotate(call, site)
        return site

    construct = dotted(func).rsplit(".", 1)[-1]
    built = next((name for name in chain if name in _WRITE_CONSTRUCTS), None)
    if built and method in _STATEMENT_METHODS:  # update(X).where(...).values(...)
        construct = built
    if construct in _WRITE_CONSTRUCTS:
        site.role = Role.write
        site.construct = _plain(construct)
        _annotate(call, site)
        return site
    if construct in _READ_CONSTRUCTS:
        site.role = Role.read
        site.construct = construct
        _annotate(call, site)
        return site

    if construct in {"text", "exec_driver_sql"} and call.args:
        _classify_raw(call.args[0].value, site)
        _annotate(call, site)
        return site

    _annotate(call, site)
    return site


_STATEMENT_METHODS = frozenset(
    {
        "where",
        "filter_by",
        "values",
        "returning",
        "execution_options",
        "on_conflict_do_nothing",
        "on_conflict_do_update",
    }
)


def _plain(construct: str) -> str:
    return "insert" if construct.endswith("insert") else construct


def builds_statement(call: cst.Call) -> bool:
    """``select(X).where(...)``: SQL being built, not SQL being run."""
    chain = chain_attrs(call)
    if chain and chain[-1] in {"sa", "sqlalchemy", "sql", "postgresql"}:
        chain.pop()
    return bool(chain) and chain[-1] in _READ_CONSTRUCTS | _WRITE_CONSTRUCTS | {"text"}


def _unwraps_write(call: cst.Call) -> bool:
    """``(await s.execute(update(X)...returning(X.stock))).scalar_one()`` reads
    the result of a write, not the table."""
    return any(
        name in _WRITE_CONSTRUCTS
        for inner in collect_calls(call.func)
        for name in chain_attrs(inner)
    )


def _is_read(method: str, chain: list[str], call: cst.Call) -> bool:
    """``get`` is the one read name that is also every mapping's method, so it
    counts only in its ORM forms: ``session.get(Item, id)``, ``get_one`` and
    ``query(Item).get(id)``. ``payload.get("name")`` reads no database."""
    if method in {"get", "get_one"}:
        return "query" in chain or _names_a_model(call)
    return any(name in READ_METHODS and name != "get" for name in [method, *chain])


def _names_a_model(call: cst.Call) -> bool:
    if not call.args:
        return False
    name = dotted(call.args[0].value).rsplit(".", 1)[-1]
    return name[:1].isupper() and name not in _KNOWN_NON_MODELS


def _narrow_ambiguous(call: cst.Call, site: Site) -> None:
    """Inspect the argument of ``execute`` to decide read vs write."""
    if not call.args:
        return
    arg = call.args[0].value

    if isinstance(arg, cst.Call):
        name = dotted(arg.func).rsplit(".", 1)[-1]
        chain = chain_attrs(arg)
        for candidate in [name, *chain]:
            if candidate in _WRITE_CONSTRUCTS:
                site.role = Role.write
                site.construct = _plain(candidate)
                return
            if candidate in _READ_CONSTRUCTS:
                site.role = Role.read
                site.construct = candidate
                return
        if name in {"text", "exec_driver_sql"} and arg.args:
            _classify_raw(arg.args[0].value, site)
            return

    if isinstance(arg, (cst.SimpleString, cst.FormattedString, cst.ConcatenatedString)):
        _classify_raw(arg, site)
        return

    if isinstance(arg, cst.Name):
        # execute(stmt) where stmt was built earlier; the linker resolves it.
        site.role = Role.unknown
        site.target_name = arg.value


def _classify_raw(node: cst.BaseExpression, site: Site) -> None:
    literal = string_literal(node)
    if literal is None:
        site.dynamic_sql = True
        site.role = Role.unknown
        return
    site.raw_sql = literal
    leading = _LEADING_KEYWORD_RE.match(literal.lstrip())
    keyword = leading.group(1).lower() if leading else ""
    if keyword in {"update", "insert", "delete", "merge", "truncate"}:
        site.role = Role.write
        site.construct = "raw_write"
    elif keyword in {"select", "with", "table", "values"}:
        site.role = Role.read
        site.construct = "raw_read"
    elif _SQL_WRITE_RE.search(literal):
        site.role = Role.write
        site.construct = "raw_write"
    elif _SQL_READ_RE.search(literal):
        site.role = Role.read
        site.construct = "raw_read"
    if _FOR_UPDATE_RE.search(literal):
        site.guards.add(GUARD_RAW_FOR_UPDATE)
    if _ADVISORY_RE.search(literal):
        site.guards.add(GUARD_ADVISORY_LOCK)
    if _ON_CONFLICT_RE.search(literal):
        site.guards.add(GUARD_ON_CONFLICT)


def _annotate(call: cst.Call, site: Site) -> None:
    site.models = model_names(call)
    site.columns = column_names(call)
    # ``update(Item).values(stock=new_stock)`` names the written column as a
    # keyword, not as an attribute, so column_names alone never sees it.
    for column in [*assignments(call), *(c for c, _ in conditions(call))]:
        if column not in site.columns:
            site.columns.append(column)
    for inner in [call, *collect_calls(call)]:
        name = dotted(inner.func).rsplit(".", 1)[-1]
        if name in {"text", "exec_driver_sql"} and inner.args:
            if _is_dynamic_string(inner.args[0].value):
                site.dynamic_sql = True
        if name == "select":
            site.selected |= {
                arg.value.attr.value
                for arg in inner.args
                if isinstance(arg.value, cst.Attribute) and column_names(arg.value)
            }
        if name.lower() in _AGGREGATES:
            site.aggregate = True
    first = call.args[0].value if call.args else None
    if isinstance(first, cst.FormattedString):
        # `Conflict(f"only {n} left")` and `log.info(f"...")` are not queries.
        words = "?".join(p.value for p in first.parts if isinstance(p, cst.FormattedStringText))
        if site.method in AMBIGUOUS_METHODS or _SQL_SHAPE_RE.search(words):
            site.dynamic_sql = True


_ISOLATION_GUARDS = {
    "SERIALIZABLE": GUARD_SERIALIZABLE,
    "REPEATABLE READ": GUARD_REPEATABLE_READ,
}


def isolation_level(call: cst.Call) -> str | None:
    """The guard an explicit isolation level on this call amounts to.

    ``create_engine(isolation_level="SERIALIZABLE")``,
    ``execution_options={"isolation_level": ...}`` or ``SET TRANSACTION``.
    """
    levels: list[str | None] = []

    class _V(cst.CSTVisitor):
        def visit_Arg(self, arg: cst.Arg) -> None:
            if arg.keyword is not None and arg.keyword.value == "isolation_level":
                levels.append(string_literal(arg.value))

        def visit_DictElement(self, element: cst.DictElement) -> None:
            if string_literal(element.key) == "isolation_level":
                levels.append(string_literal(element.value))

        def visit_SimpleString(self, node: cst.SimpleString) -> None:
            match = _SET_ISOLATION_RE.search(string_literal(node) or "")
            if match:
                levels.append(" ".join(match.group(1).split()))

    call.visit(_V())
    for level in levels:
        guard = _ISOLATION_GUARDS.get((level or "").upper().replace("_", " "))
        if guard:
            return guard
    return None


_ENGINE_FACTORIES = frozenset({"create_engine", "create_async_engine"})
_SESSION_FACTORIES = frozenset({"sessionmaker", "async_sessionmaker"})


def engine_isolation(tree: cst.CSTNode) -> str | None:
    """The isolation every engine in a module is opened with, if they agree.

    A module that opens one SERIALIZABLE engine beside an ordinary one says
    nothing about which of them a handler got its session from.
    """
    calls = [(dotted(c.func).rsplit(".", 1)[-1], isolation_level(c)) for c in collect_calls(tree)]
    makers = {level for name, level in calls if name in _SESSION_FACTORIES}
    levels = makers if any(makers) else {lvl for name, lvl in calls if name in _ENGINE_FACTORIES}
    return levels.pop() if len(levels) == 1 else None
