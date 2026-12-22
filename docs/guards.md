# The recognised guard list

People whose handler was flagged want to know why, and people whose handler was
not flagged want to know what cleared it. Both answers are here.

A read-decide-write window is only reported when nothing on the path protects
it. Each window is judged on its own, across every function it passes through:
a row lock taken in a repository method counts for a check made in the route,
and a lock around one window does nothing for the next one in the same handler.
These are the guards RaceGuard recognises, each named verbatim in
`Finding.guard_found`.

| Guard | What it takes to count | What looks similar and does not count |
|---|---|---|
| `with_for_update`, `raw_for_update` | a row lock on the table being decided on, or on the parent of a row being inserted, taken before the value is read and held until the write | a lock taken after the read, unless `refresh` reads the row again; a lock that a `commit` in between lets go of; a lock on an unrelated table (**partial**) |
| `atomic_expression` | an `UPDATE` that computes the column itself, `stock=Item.stock - qty`, and repeats in its `WHERE` any check made earlier | an atomic decrement behind an unlocked `if`, with no condition of its own |
| `conditional_update` | an `UPDATE` that sets a column its `WHERE` also tests, `WHERE used = false` | an `UPDATE` that stores a value computed from the earlier read |
| `lock` | one shared lock held over the check, the write and the commit, directly or through a `@contextmanager` of your own | a lock keyed by something other than the row, such as one per user around stock everyone shares; a lock created per request, a `Semaphore` above 1, two different locks, a lock released before the commit |
| `version_check` | the `WHERE` compares a version column or the value read, and the result is checked; or the mapper sets `version_id_col` | the same `UPDATE` with its `rowcount` never looked at (**partial**) |
| `unique_constraint` | a unique constraint or index covering the looked-up columns, in the models or a migration | `except IntegrityError` with no constraint found to raise it |
| `on_conflict` | `on_conflict_do_nothing` or `on_conflict_do_update` on the insert | the same insert behind a count, which uniqueness does not bound |
| `advisory_lock` | `pg_advisory_xact_lock` or `pg_advisory_lock` before the read | |
| `serializable` | SERIALIZABLE set on the engine in use, or in the transaction before the read | REPEATABLE READ (**partial**); another handler's setting |
| `exclusive_create` | `open(path, "x")` or `O_EXCL`, for files | `path.exists()` then `open(path, "w")` |
| `no_await` | process memory checked and written in an `async def` with no `await` in between, so the event loop runs nothing else | the same code in a `def` handler, or with an `await` in the middle |

A `lock` from `asyncio` or `threading`, and `no_await`, only cover one process. With several
workers, use a row lock or a conditional `UPDATE` instead.

Suppressed candidates are not thrown away. `raceguard scan --format json` lists
them under `guarded`, and `guarded_by` maps each guard to the ids it cleared.
Writes that never needed a check, such as a conditional `UPDATE`, are listed
too, so a false positive rate can be computed from one scan.

## SERIALIZABLE with and without a retry

PostgreSQL's Serializable Snapshot Isolation detects read-write dependency
cycles and aborts one transaction with SQLSTATE 40001. The data stays correct,
so the candidate is suppressed. PostgreSQL deliberately provides **no automatic
retry**, because it cannot know what logic produced the statements, so without
one the losing request returns a 500. The suppressed record then carries
`guard_partial: "serializable isolation, no retry wrapper"`. With a retry the
guard is named `serializable+retry_wrapper`.

A retry wrapper is only sound if it is bounded, backs off, and
actually re-issues. An `except` that catches 40001 and continues silently
discards that transaction's writes, which is a data-loss bug wearing the
costume of a fix; that is its own hygiene finding,
`swallowed_serialization_failure`.

## What happens with something unrecognised

If something on the path cannot be identified (a Redis lock, a custom context
manager, a function chosen at runtime) the finding drops to
**low** confidence and the unresolved symbol is named in the explanation.

RaceGuard never claims a handler is guarded by something it could not identify,
and it never claims it is unguarded either.

## Confidence policy

| Confidence | Meaning | Default CI gate |
|---|---|---|
| high | read, decision and write all linked in one scope, no guard | fails the build |
| medium | the link crosses a call boundary, or a partial guard is present | reported, SARIF note level |
| low | something on the path is unresolvable | hidden unless `--min-confidence low` |

The asymmetry is deliberate: a missed bug costs one bug, a false positive costs
the tool.
