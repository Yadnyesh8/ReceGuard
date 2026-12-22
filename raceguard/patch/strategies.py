"""Strategy selection is a table, not a model call.

This is the part a reviewer will probe hardest, so nothing here is a judgement
call made at runtime by a language model. The finding's shape picks the row;
the row picks the transformation. A model only writes the ``rationale`` string
a human reads in the diff, and it has no ability to alter the code emitted.

| Condition                                                    | Strategy            |
|--------------------------------------------------------------|---------------------|
| single row counter, threshold compared then decremented       | atomic_update       |
| single row, decision logic too complex for SQL                | select_for_update   |
| create if absent, natural key identifiable                    | insert_on_conflict  |
| invariant spans rows or tables, no row can carry the lock     | advisory_lock       |
| read handed to a client that later writes back                | optimistic_version  |
| SERIALIZABLE already set but no retry wrapper                 | serializable_retry  |
| process memory read then written across an await              | asyncio_lock        |
| file existence checked then the file written                  | exclusive_create    |

``atomic_update`` is preferred whenever it fits. It adds no lock, no round
trip, and nothing for a reviewer to object to.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..contracts import Finding, Invariant, Strategy, StrategyOption


@dataclass
class Decision:
    strategy: Strategy
    reason: str
    needs_migration: bool = False
    confidence: str = "high"


# What each strategy costs, and when it is the better pick. Fixed text, like
# the table above: the ranking is reviewable and never a model's opinion.
COSTS: dict[Strategy, tuple[str, str, bool]] = {
    "atomic_update": (
        "no lock beyond the one statement and no extra round trip",
        "the decision is a comparison the database can evaluate in a WHERE clause",
        False,
    ),
    "select_for_update": (
        "holds a row lock until commit, so requests for the same row queue; "
        "locking rows in inconsistent order across handlers can deadlock",
        "the decision needs application logic between the read and the write",
        False,
    ),
    "insert_on_conflict": (
        "needs a unique index, which is a migration, and existing duplicates "
        "must be cleaned before the index can be built",
        "the rule is 'at most one row per key'",
        True,
    ),
    "advisory_lock": (
        "serialises every request for the same key, including ones that would "
        "not have conflicted, and every handler must agree on the key",
        "the rule spans several rows and no single row can carry the lock",
        False,
    ),
    "optimistic_version": (
        "takes no lock, but the loser gets a 409 and must retry, and it needs a "
        "version column, which is a migration",
        "conflicts are rare, or the read goes to a client that writes back later",
        True,
    ),
    "serializable_retry": (
        "PostgreSQL aborts one side with SQLSTATE 40001, so the transaction "
        "needs a retry loop and throughput drops as contention rises",
        "the invariant is too complex to express as a lock or a predicate",
        False,
    ),
    "asyncio_lock": (
        "serialises the section inside one process only; a second worker or "
        "replica has its own memory, so state shared across processes needs the "
        "database or Redis instead",
        "the state lives in process memory and the app runs one worker",
        False,
    ),
    "exclusive_create": (
        "open(path, 'x') or os.O_CREAT|O_EXCL makes the file system reject the "
        "second creator atomically; it does not cover network file systems that "
        "ignore O_EXCL",
        "the rule is 'only the first request creates this file'",
        False,
    ),
}

# The technique's usual name, what one request pays, and the idiom. Names in
# braces come from the finding, so the example reads like the code it fixes.
GUIDANCE: dict[Strategy, tuple[str, str, str]] = {
    "atomic_update": (
        "atomic_conditional_update",
        "one statement; requests for the same row wait only while it runs",
        """result = {aw}{session}.execute(
    update({model})
    .where({model}.id == {key}, {condition})
    .values({column}={value})
)
if result.rowcount == 0:
    raise HTTPException(409)""",
    ),
    "select_for_update": (
        "pessimistic_row_lock",
        "same-row requests wait for the whole transaction, so p95 grows with "
        "contention; other rows are unaffected",
        """row = {aw}{session}.scalar(
    select({model}).where({model}.id == {key}).with_for_update()
)
# check and write `row` here, before the commit that releases it""",
    ),
    "optimistic_version": (
        "optimistic_versioning",
        "no waiting; a request that loses pays for its retry",
        """result = {aw}{session}.execute(
    update({model})
    .where({model}.id == {key}, {model}.version == row.version)
    .values({column}=new_value, version={model}.version + 1)
)
if result.rowcount == 0:
    raise HTTPException(409, "changed by another request, retry")""",
    ),
    "insert_on_conflict": (
        "db_unique_constraint",
        "one index lookup per insert; only inserts of the same key wait",
        """# with UniqueConstraint(...) on the table
try:
    {session}.add(row)
    {aw}{session}.commit()
except IntegrityError:
    {aw}{session}.rollback()
    raise HTTPException(409) from None""",
    ),
    "advisory_lock": (
        "advisory_lock",
        "one extra round trip, and same-key requests wait for the whole transaction",
        """{aw}{session}.execute(
    select(func.pg_advisory_xact_lock(func.hashtext({lock_key})))
)
# read, check and write here""",
    ),
    "serializable_retry": (
        "serializable_retry",
        "nothing until two requests conflict, then a full transaction is redone",
        """for attempt in range(5):
    try:
        ...  # the whole transaction, including the read
        break
    except DBAPIError as exc:
        if attempt == 4 or getattr(exc.orig, "sqlstate", None) != "40001":
            raise""",
    ),
    "asyncio_lock": (
        "asyncio_lock",
        "requests for the same key wait; one lock for every key would make all of them wait",
        """LOCKS: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

async with LOCKS[key]:
    ...  # read, await and write here""",
    ),
    "exclusive_create": (
        "atomic_file_exclusive_create",
        "no waiting; every creator but the first fails at once",
        """try:
    with open(path, "x") as handle:
        handle.write(content)
except FileExistsError:
    raise HTTPException(409) from None""",
    ),
}

# Every strategy that closes each window shape, best first. The decision table
# in choose() picks rank 1; this lists the rest in the order to consider them.
CANDIDATES: dict[str, tuple[Strategy, ...]] = {
    "oversell": (
        "atomic_update",
        "select_for_update",
        "optimistic_version",
        "serializable_retry",
    ),
    "single_use": (
        "atomic_update",
        "insert_on_conflict",
        "select_for_update",
        "serializable_retry",
    ),
    "duplicate_insert": ("insert_on_conflict", "advisory_lock", "serializable_retry"),
    "aggregate_limit": ("advisory_lock", "select_for_update", "serializable_retry"),
    "conservation": ("select_for_update", "atomic_update", "serializable_retry"),
    "lost_update": (
        "optimistic_version",
        "atomic_update",
        "select_for_update",
        "serializable_retry",
    ),
    "async_shared_memory": ("asyncio_lock", "atomic_update", "select_for_update"),
    "file_toctou": ("exclusive_create", "asyncio_lock", "advisory_lock"),
}


_PLACEHOLDERS = {
    "model": "Model",
    "column": "column",
    "key": "row_id",
    "amount": "amount",
    "session": "session",
    "lock_key": '"resource:" + str(row_id)',
}


def ranked(
    finding: Finding,
    invariant: Invariant | None,
    chosen: Strategy,
    names: dict[str, str] | None = None,
) -> list[StrategyOption]:
    """The chosen strategy first, then every other one that fits this shape."""
    names = {**_PLACEHOLDERS, "aw": "await " if finding.is_async else "", **(names or {})}
    column = f"{names['model']}.{names['column']}"
    if finding.pattern == "oversell":
        amount = names["amount"]
        names |= {"condition": f"{column} >= {amount}", "value": f"{column} - {amount}"}
    else:  # compare and swap: right for a flag, a counter or a bid alike
        names |= {"condition": f"{column} == value_read", "value": "new_value"}
    kind = invariant.kind if invariant else None
    shape = "conservation" if kind == "conservation" else finding.pattern
    order = [chosen, *(s for s in CANDIDATES.get(shape, ()) if s != chosen)]
    options = []
    for rank, strategy in enumerate(order, start=1):
        cost, prefer_when, migration = COSTS[strategy]
        remediation, latency, example = GUIDANCE[strategy]
        options.append(
            StrategyOption(
                rank=rank,
                strategy=strategy,
                cost=cost,
                prefer_when=prefer_when,
                needs_migration=migration,
                remediation=remediation,
                latency=latency,
                example=example.format_map(names),
            )
        )
    return options


def choose(finding: Finding, invariant: Invariant | None = None) -> Decision:
    kind = invariant.kind if invariant else None

    # SERIALIZABLE without a retry wrapper: the isolation level is already
    # there and the only thing missing is the loop that makes it correct.
    if finding.guard_partial and "serializable" in finding.guard_partial:
        return Decision(
            strategy="serializable_retry",
            reason=(
                "the transaction already runs at SERIALIZABLE, so PostgreSQL will "
                "detect the read-write dependency cycle and abort one side with "
                "SQLSTATE 40001. What is missing is the retry: without it the "
                "abort reaches the user as a 500. PostgreSQL deliberately provides "
                "no automatic retry because it cannot know what logic produced the "
                "statements, so the application must re-issue the whole transaction "
                "including the decision."
            ),
        )

    if finding.pattern == "async_shared_memory":
        return Decision(
            strategy="asyncio_lock",
            reason=(
                "the value lives in process memory, where no database guard reaches. "
                "An asyncio.Lock held from the read to the write stops another "
                "coroutine running in between; with several workers the state has "
                "to move to the database, where atomic_update applies."
            ),
        )

    if finding.pattern == "file_toctou":
        return Decision(
            strategy="exclusive_create",
            reason=(
                "an exists() check followed by a write leaves a gap the file system "
                "can close itself: open(path, 'x') fails with FileExistsError for "
                "every creator but the first, so the check becomes the write."
            ),
        )

    if finding.pattern == "duplicate_insert" or kind == "duplicate_insert":
        return Decision(
            strategy="insert_on_conflict",
            reason=(
                "this is a create-if-absent flow with no unique constraint, so there "
                "is no atomic guard for the code to lean on. The constraint IS the "
                "fix and the code change is secondary: the migration must ship with "
                "the diff or the code change alone does nothing."
            ),
            needs_migration=True,
        )

    if finding.pattern == "aggregate_limit" or kind == "aggregate_limit":
        return Decision(
            strategy="advisory_lock",
            reason=(
                "the rule spans multiple rows, so no single row can carry the lock. "
                "A transaction scoped advisory lock keyed by the group serialises "
                "just this critical section; the _xact_ variant releases on commit, "
                "which is what you want behind a connection pool."
            ),
        )

    if finding.pattern == "oversell" or kind == "non_negative":
        # The decision has to be expressible in SQL for this to be safe. A
        # decision site that calls out to Python the database cannot evaluate
        # keeps the read where it is and locks the row instead.
        if _decision_fits_in_sql(finding):
            return Decision(
                strategy="atomic_update",
                reason=(
                    "the threshold comparison can move into the WHERE clause, so the "
                    "database evaluates it under its own row lock in a single "
                    "statement. rowcount 0 then means the guard rejected the request. "
                    "This adds no lock, no extra round trip, and nothing for a "
                    "reviewer to object to, which is why it is preferred whenever it "
                    "fits."
                ),
            )
        return Decision(
            strategy="select_for_update",
            reason=(
                "the decision involves logic the database cannot evaluate, so it "
                "cannot move into a WHERE clause. The read takes a row lock instead "
                "and the write stays in the same transaction."
            ),
        )

    if finding.pattern == "single_use" or kind == "single_use":
        return Decision(
            strategy="atomic_update",
            reason=(
                "flipping the consumption flag conditionally in one statement "
                "(WHERE ... AND used = false) makes the check and the write atomic. "
                "rowcount 0 means somebody else consumed it first."
            ),
        )

    if kind == "conservation":
        return Decision(
            strategy="select_for_update",
            reason=(
                "value moves between rows and the total must not change, so both "
                "rows have to be held for the duration. The generated code locks "
                "them in primary key order: locking in inconsistent order across "
                "handlers trades a race for a deadlock."
            ),
        )

    # A blind overwrite with no threshold: nothing to move into a WHERE clause.
    return Decision(
        strategy="optimistic_version",
        reason=(
            "the handler reads a value and writes it back with no decision in "
            "between, so there is no predicate to push into SQL. A version column "
            "makes the write conditional on the row not having changed since the "
            "read; rowcount 0 means somebody else won and the caller gets a 409. "
            "This is the same mechanism the web exposes as ETag plus If-Match."
        ),
        needs_migration=True,
    )


def _decision_fits_in_sql(finding: Finding) -> bool:
    """Can the decision move into a WHERE clause?

    A comparison between a column and a value can. A call into application
    code, a regex, a pricing engine, or anything the database has never heard
    of cannot, and pretending otherwise would generate a patch that changes
    behaviour rather than fixing a race.
    """
    if finding.decision_site is None:
        return False
    snippet = finding.decision_site.snippet
    if not snippet:
        return False
    disqualifying = (
        "await ",
        "requests.",
        "httpx.",
        "json.",
        "re.match",
        "re.search",
        "datetime.now",
        "random.",
    )
    if any(token in snippet for token in disqualifying):
        return False
    # A bare function call inside the test is application logic, not SQL.
    stripped = snippet.split(":", 1)[0]
    if "(" in stripped and not any(
        token in stripped for token in ("len(", "int(", "float(", "Decimal(")
    ):
        return False
    return any(op in snippet for op in ("<", ">", "<=", ">=", "=="))
