"""lost_update: read a value, write it back, no decision in between.

The blind overwrite. Two requests both read version A, both write their own
derived value, and one of the two writes silently disappears. There is no
threshold to move into a WHERE clause, so the fix is a row lock or an
optimistic version column rather than an atomic expression.
"""

from __future__ import annotations

from ...contracts import Finding
from .base import (
    RuleContext,
    decision_between,
    linked,
    register,
    windows,
)


@register("lost_update")
def detect(ctx: RuleContext) -> list[Finding]:
    findings: list[Finding] = []
    for read, write in windows(ctx):
        if ctx.is_settled("lost_update", read) or ctx.is_claimed(read, write):
            continue
        if not linked(read, write, ctx.analysis):
            continue
        decision = decision_between(read, write, ctx.analysis)
        # A threshold decision is oversell's territory, not this rule's.
        if decision is not None and decision.is_threshold:
            continue
        # Nothing is lost unless the written value depended on the row:
        # either computed from it, or chosen by a test of the same column.
        # This is what keeps a rename, a delete and a child insert out.
        if not (write.derived or write.kind == "helper_call" or _decides_column(decision, write)):
            continue
        # An existence test followed by an insert is duplicate_insert.
        if decision is not None and decision.is_existence and write.kind == "call":
            if write.site is not None and write.site.construct in {"insert", "orm_add"}:
                continue
        findings.append(
            ctx.report(
                pattern="lost_update",
                read=read,
                write=write,
                decision=decision,
                explanation=(
                    "a value read from the database is written back without "
                    "anything holding the row in between"
                ),
            )
        )
    return findings


def _decides_column(decision, write) -> bool:
    return decision is not None and bool(set(decision.columns) & set(write.columns))
