"""duplicate_insert: create-if-absent with no unique constraint to lean on.

    existing = select(...).where(email == e)
    if existing is None:
        session.add(User(email=e))     # <- two requests both saw None

Without a unique index there is no atomic guard available at all, which is why
the patch for this pattern always carries a migration alongside the code diff.
"""

from __future__ import annotations

from ...contracts import Finding
from .base import (
    INSERTING,
    RuleContext,
    decision_between,
    register,
    windows,
)


@register("duplicate_insert")
def detect(ctx: RuleContext) -> list[Finding]:
    findings: list[Finding] = []
    for read, write in windows(ctx):
        if ctx.is_settled("duplicate_insert", read) or write.site is None:
            continue
        if write.site.construct not in INSERTING:
            continue
        decision = decision_between(read, write, ctx.analysis)
        if decision is None or not decision.is_existence:
            continue
        # Loading a parent row and creating a child is not create-if-absent:
        # past `if user is None: raise`, the row is known to exist.
        if not decision.row_absent_at(write.seq):
            continue
        key_columns = set(_key_columns(read, decision)) | set(write.columns)
        findings.append(
            ctx.report(
                pattern="duplicate_insert",
                read=read,
                write=write,
                decision=decision,
                models=read.models or write.models,
                columns=sorted(key_columns) or None,
                explanation=(
                    "the handler checks whether a row exists and inserts one "
                    "when it does not, with no unique constraint making that "
                    "pair atomic"
                ),
            )
        )
    return findings


def _key_columns(read, decision) -> list[str]:
    columns = [c for c in read.columns if c not in {"id", "pk"}]
    return columns or [c for c in decision.columns if c not in {"id", "pk"}]
