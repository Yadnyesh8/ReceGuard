"""aggregate_limit: a rule spanning multiple rows, checked then extended.

    count = select(count()).where(team_id == t)
    if count >= 5: reject
    session.add(Member(...))        # <- both requests counted 4

No single row can carry the lock, which is why the remediation for this shape
is usually an advisory lock keyed by the group rather than SELECT FOR UPDATE.
"""

from __future__ import annotations

import libcst as cst

from ...contracts import Finding
from ..matchers import dotted
from .base import (
    INSERTING,
    RuleContext,
    decision_between,
    register,
    windows,
)

_AGGREGATES = {"count", "sum", "avg", "min", "max", "total"}


@register("aggregate_limit")
def detect(ctx: RuleContext) -> list[Finding]:
    findings: list[Finding] = []
    for read, write in windows(ctx):
        if ctx.is_settled("aggregate_limit", read) or not _is_aggregate(read) or write.site is None:
            continue
        if write.site.construct not in INSERTING:
            continue
        decision = decision_between(read, write, ctx.analysis)
        if decision is None or not decision.is_threshold:
            continue
        findings.append(
            ctx.report(
                pattern="aggregate_limit",
                read=read,
                write=write,
                decision=decision,
                models=write.models or read.models,
                explanation=(
                    "a count across rows is compared against a limit and then "
                    "another row is added, so no single row carries the "
                    "decision"
                ),
            )
        )
    return findings


def _is_aggregate(read) -> bool:
    if read.method in _AGGREGATES or read.aggregate:
        return True
    if read.raw_sql and any(f"{fn}(" in read.raw_sql.lower() for fn in _AGGREGATES):
        return True
    node = read.node
    found = False

    class _V(cst.CSTVisitor):
        def visit_Call(self, call: cst.Call) -> None:
            nonlocal found
            name = dotted(call.func).rsplit(".", 1)[-1].lower()
            if name in _AGGREGATES:
                found = True

    if isinstance(node, cst.CSTNode):
        node.visit(_V())
    return found
