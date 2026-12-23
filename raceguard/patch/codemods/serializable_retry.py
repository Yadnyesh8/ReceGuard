"""serializable_retry: the loop that makes SERIALIZABLE actually correct.

PostgreSQL's Serializable Snapshot Isolation detects read-write dependency
cycles and aborts one transaction with SQLSTATE 40001. It deliberately provides
no automatic retry, because it cannot know what logic produced the statements,
so the application must re-issue the WHOLE transaction including the decision.

Every loop emitted here is bounded, backs off exponentially with jitter, and
re-raises after the cap. A bare `while True` is never emitted, and an `except`
that catches 40001 and continues without retrying is the bug this fixes, not
the fix.
"""

from __future__ import annotations

import libcst as cst
from libcst.codemod.visitors import AddImportsVisitor

from .base import StrategyCommand

DESCRIPTION = "Wrap the transaction in a bounded retry for serialization failures."

RETRY_HELPER_ASYNC = '''\
def retry_on_serialization_failure(max_attempts: int = 5, base_delay: float = 0.05):
    """Retry a transaction that PostgreSQL aborted for a serialization failure.

    Bounded, exponential, jittered, and it re-raises once the cap is reached.
    The whole transaction is re-issued, decision logic included: retrying only
    the write would replay a decision made against a snapshot that no longer
    exists.

    40001 serialization_failure, 40P01 deadlock_detected.
    """

    def decorator(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            last: Exception | None = None
            for attempt in range(max_attempts):
                try:
                    return await fn(*args, **kwargs)
                except DBAPIError as exc:
                    code = getattr(getattr(exc, "orig", None), "sqlstate", None) or getattr(
                        getattr(exc, "orig", None), "pgcode", None
                    )
                    if code not in ("40001", "40P01"):
                        raise
                    last = exc
                    if attempt == max_attempts - 1:
                        break
                    # The failed transaction has to end before the same session is reused.
                    for value in (*args, *kwargs.values()):
                        if hasattr(value, "rollback"):
                            ended = value.rollback()
                            if inspect.isawaitable(ended):
                                await ended
                    delay = base_delay * (2**attempt)
                    await asyncio.sleep(delay + random.uniform(0, delay))
            raise last
        return wrapper

    return decorator
'''

# The sync twin. Emitting the async helper onto a `def` handler produces
# `await fn(...)` on a plain function, which raises TypeError on the first
# request instead of retrying anything.
RETRY_HELPER_SYNC = '''\
def retry_on_serialization_failure(max_attempts: int = 5, base_delay: float = 0.05):
    """Retry a transaction that PostgreSQL aborted for a serialization failure.

    Bounded, exponential, jittered, and it re-raises once the cap is reached.
    The whole transaction is re-issued, decision logic included: retrying only
    the write would replay a decision made against a snapshot that no longer
    exists.

    40001 serialization_failure, 40P01 deadlock_detected.
    """

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            last: Exception | None = None
            for attempt in range(max_attempts):
                try:
                    return fn(*args, **kwargs)
                except DBAPIError as exc:
                    code = getattr(getattr(exc, "orig", None), "sqlstate", None) or getattr(
                        getattr(exc, "orig", None), "pgcode", None
                    )
                    if code not in ("40001", "40P01"):
                        raise
                    last = exc
                    if attempt == max_attempts - 1:
                        break
                    # The failed transaction has to end before the same session is reused.
                    for value in (*args, *kwargs.values()):
                        if hasattr(value, "rollback"):
                            value.rollback()
                    delay = base_delay * (2**attempt)
                    time.sleep(delay + random.uniform(0, delay))
            raise last
        return wrapper

    return decorator
'''


class SerializableRetryCommand(StrategyCommand):
    DESCRIPTION = DESCRIPTION

    def leave_Module(self, original: cst.Module, updated: cst.Module) -> cst.Module:
        modules = ("asyncio", "inspect") if self.target.is_async else ("time",)
        for module in (*modules, "functools", "random"):
            AddImportsVisitor.add_needed_import(self.context, module)
        AddImportsVisitor.add_needed_import(self.context, "sqlalchemy.exc", "DBAPIError")

        helper = cst.parse_module(RETRY_HELPER_ASYNC if self.target.is_async else RETRY_HELPER_SYNC)
        body = list(updated.body)
        insert_at = 0
        for index, statement in enumerate(body):
            if isinstance(statement, (cst.Import, cst.ImportFrom)):
                insert_at = index + 1
            elif isinstance(statement, cst.SimpleStatementLine) and any(
                isinstance(s, (cst.Import, cst.ImportFrom)) for s in statement.body
            ):
                insert_at = index + 1
        self.notes.append(
            "SERIALIZABLE without a retry wrapper converts silent data corruption "
            "into user visible 500s; the wrapper is what completes the guard"
        )
        return updated.with_changes(body=body[:insert_at] + list(helper.body) + body[insert_at:])

    def leave_FunctionDef(self, original, updated):
        if original.name.value != self.target.handler:
            return super().leave_FunctionDef(original, updated)
        decorator = cst.Decorator(
            decorator=cst.parse_expression("retry_on_serialization_failure()")
        )
        # Innermost, i.e. LAST in the list. `@router.post(...)` registers the
        # function it receives and returns it unchanged; a retry wrapper
        # stacked above the route decorator wraps the return value while the
        # router keeps serving the unwrapped handler, so the guard would never
        # execute on a single request.
        updated = updated.with_changes(decorators=[*updated.decorators, decorator])
        return super().leave_FunctionDef(original, updated)
