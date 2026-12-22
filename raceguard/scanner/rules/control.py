"""control: a write that is safe because it never checks first.

    update(Item).where(Item.id == i, Item.stock >= n).values(stock=Item.stock - n)

There is no window here to clear, so no other rule sees it. It is recorded as a
suppressed control all the same: this is what the repaired version of a race
looks like, and a false positive rate needs to know how many of them there were.
"""

from __future__ import annotations

from ...contracts import Confidence, Finding, Pattern
from ..matchers import (
    GUARD_ATOMIC_EXPRESSION,
    GUARD_CONDITIONAL_UPDATE,
    GUARD_ON_CONFLICT,
    GUARD_UNIQUE_CONSTRAINT,
    GUARD_VERSION_CHECK,
)
from .base import INSERTING, RuleContext, Triage, register, unique_on


@register("control")
def detect(ctx: RuleContext) -> list[Finding]:
    findings: list[Finding] = []
    for write in ctx.analysis.writes:
        if write.site is None or id(write) in ctx.judged:
            continue
        found = _control(ctx, write)
        if found is None:
            continue
        pattern, guard = found
        findings.append(
            ctx.report(
                pattern=pattern,
                read=write.site,
                write=write,
                decision=None,
                confidence=Confidence.high,
                triage=Triage(guard),
                explanation="the check and the write are one statement, so nothing fits in between",
            )
        )
    return findings


def _control(ctx: RuleContext, write) -> tuple[Pattern, str] | None:
    if write.site.construct == "insert" or write.site.construct in INSERTING - {"raw_write"}:
        if GUARD_ON_CONFLICT in write.guards:
            return "duplicate_insert", GUARD_ON_CONFLICT
        if ctx.analysis.integrity_guarded and unique_on(ctx, write.models, set()):
            return "duplicate_insert", GUARD_UNIQUE_CONSTRAINT
        return None
    if not write.sets or write.stale:
        return None
    if write.pinned:
        checked = id(write.site) in ctx.analysis.checked
        return ("lost_update", GUARD_VERSION_CHECK) if checked else None
    if write.tests & write.sets:
        if write.atomic:
            return "oversell", GUARD_ATOMIC_EXPRESSION
        return "single_use", GUARD_CONDITIONAL_UPDATE
    return ("lost_update", GUARD_ATOMIC_EXPRESSION) if write.atomic else None
