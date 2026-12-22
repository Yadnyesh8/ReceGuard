"""single_use: a token, voucher, invite, or one time action consumed twice.

    coupon = read()
    if coupon.redeemed: reject
    coupon.redeemed = True          # <- both requests saw False

Structurally close to oversell, but the decision is a boolean state check
rather than a threshold, and the invariant is "consumed at most once" rather
than "never below zero".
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

_CONSUMPTION_WORDS = (
    "used",
    "redeem",
    "consumed",
    "claimed",
    "active",
    "revoked",
    "spent",
    "applied",
    "accepted",
    "processed",
    "status",
    "state",
)


@register("single_use")
def detect(ctx: RuleContext) -> list[Finding]:
    findings: list[Finding] = []
    for read, write in windows(ctx):
        if ctx.is_settled("single_use", read) or not linked(read, write, ctx.analysis):
            continue
        decision = decision_between(read, write, ctx.analysis)
        if decision is None or decision.is_threshold:
            continue
        column = _consumption_column(decision, write)
        if column is None:
            continue
        # `if coupon is None: 404` then `coupon.used = True` tests that the
        # row exists, not that it is unused: nothing is consumed twice
        # unless the decision read the flag the write flips.
        if decision.columns and column not in decision.columns:
            continue
        if not decision.columns and decision.is_existence and not _deletes(write):
            continue
        findings.append(
            ctx.report(
                pattern="single_use",
                read=read,
                write=write,
                decision=decision,
                columns=[column],
                explanation=(
                    f"'{column}' is checked and then flipped in the same "
                    f"handler, so two overlapping requests can both consume "
                    f"the same one time value"
                ),
            )
        )
    return findings


def _consumption_column(decision, write) -> str | None:
    # The write has to consume something. `if not user.is_active: raise` then
    # `user.name = body.name` tests a state word and flips nothing; deleting
    # the row is the one write that consumes it without naming a column.
    candidates = list(write.columns) + (list(decision.columns) if _deletes(write) else [])
    for name in candidates:
        lowered = name.lower()
        if any(word in lowered for word in _CONSUMPTION_WORDS):
            return name
    return None


def _deletes(write) -> bool:
    return write.site is not None and write.site.construct in {"orm_delete", "delete"}
