"""Shared context and registry for the pattern rules.

One module per pattern, each independently testable. A rule receives a fully
built ``RuleContext`` and returns zero or more findings; it never parses,
never touches the filesystem, and never decides suppression.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from ...contracts import CodeSpan, Confidence, Finding, Origin, Pattern, Place
from ..dataflow import Decision, HandlerAnalysis, Write
from ..dataflow import Origin as Sited
from ..matchers import (
    GUARD_ADVISORY_LOCK,
    GUARD_ATOMIC_EXPRESSION,
    GUARD_CONDITIONAL_UPDATE,
    GUARD_LOCK,
    GUARD_ON_CONFLICT,
    GUARD_REPEATABLE_READ,
    GUARD_SERIALIZABLE,
    GUARD_UNIQUE_CONSTRAINT,
    GUARD_VERSION_CHECK,
    ROW_LOCKS,
    Site,
)
from ..project import Helper, ProjectIndex
from ..routes import HandlerInfo


@dataclass
class RuleContext:
    file: str
    handler: HandlerInfo
    analysis: HandlerAnalysis
    route: str | None
    source_lines: list[str]
    table_of_model: dict[str, str] = field(default_factory=dict)
    unique_keys: dict[str, list[tuple[str, ...]]] = field(default_factory=dict)
    parents: dict[str, dict[str, str]] = field(default_factory=dict)
    versioned: set[str] = field(default_factory=set)
    isolation: set[str] = field(default_factory=set)  # of the engine in reach
    index: ProjectIndex | None = None
    # (read, write) statement pairs already explained by a specific pattern.
    # ``lost_update`` is the fallback and must not restate them. Keyed by
    # execution position without the tie-break, so two sites on one line
    # (`execute(select(...)).scalar_one()`) are one statement, while statements
    # inside a cross-file helper, which all REPORT the same line, stay apart.
    claimed: set[tuple[tuple, tuple]] = field(default_factory=set)
    # id(Write) of every write some rule has ruled on, cleared or not.
    judged: set[int] = field(default_factory=set)
    # (pattern, id(read)) with an open window already reported. One is enough.
    settled: set[tuple[str, int]] = field(default_factory=set)

    # -- spans ---------------------------------------------------------

    def span(self, start: int, end: int) -> CodeSpan:
        snippet = ""
        if 1 <= start <= len(self.source_lines):
            end_clamped = min(end, len(self.source_lines))
            snippet = "\n".join(self.source_lines[start - 1 : end_clamped]).strip()
            if len(snippet) > 400:
                snippet = snippet[:397] + "..."
        return CodeSpan(file=self.file, start_line=start, end_line=end, snippet=snippet)

    def tables_for(self, models: list[str]) -> list[str]:
        out: list[str] = []
        for model in models:
            table = self.table_of_model.get(model)
            if table and table not in out:
                out.append(table)
        return out

    def claim(self, read: Site, write: Write | Site) -> None:
        self.claimed.add((read.seq[:-1], write.seq[:-1]))

    def is_claimed(self, read: Site, write: Write | Site) -> bool:
        return (read.seq[:-1], write.seq[:-1]) in self.claimed

    def is_settled(self, pattern: str, read: Site) -> bool:
        return (pattern, id(read)) in self.settled

    def report(
        self,
        *,
        pattern: Pattern,
        read: Site,
        write: Write,
        decision: Decision | None,
        explanation: str,
        models: list[str] | None = None,
        columns: list[str] | None = None,
        confidence: Confidence | None = None,
        triage: Triage | None = None,
    ) -> Finding:
        """The finding for one window, already triaged: ``suppressed`` with the
        guard named when something on the path closes it."""
        self.claim(read, write)
        self.judged.add(id(write))
        triage = triage or triage_window(self, read, write, decision)
        if triage.guard is None:
            self.settled.add((pattern, id(read)))
        judged, why = base_confidence(self, read, write, decision, triage)
        used_models = models if models is not None else (read.models or write.models)
        tables = self.tables_for(used_models) or [m.lower() for m in used_models]
        places = [self.analysis.origins.get(id(part)) for part in (read, decision, write)]
        return self._finding(
            pattern=pattern,
            spans=[
                self.span(read.line, read.end_line),
                self.span(decision.line, decision.end_line) if decision else None,
                self.span(write.line, write.end_line),
            ],
            places=places,
            triage=triage,
            confidence=confidence or judged,
            explanation=f"{explanation}; {why}" if confidence is None else explanation,
            tables=tables,
            columns=columns or (write.columns or read.columns),
        )

    def report_lines(
        self,
        *,
        pattern: Pattern,
        lines: tuple[int, int | None, int],
        places: list[Sited | None],
        resource: str,
        guard: str | None,
        confidence: Confidence,
        explanation: str,
    ) -> Finding:
        """A finding from bare lines, for windows that never touch a model."""
        return self._finding(
            pattern=pattern,
            spans=[self.span(line, line) if line else None for line in lines],
            places=places,
            triage=Triage(guard),
            confidence=confidence,
            explanation=explanation,
            tables=[],
            columns=[resource],
        )

    def _finding(
        self,
        *,
        pattern: Pattern,
        spans: list[CodeSpan | None],
        places: list[Sited | None],
        triage: Triage,
        confidence: Confidence,
        explanation: str,
        tables: list[str],
        columns: list[str],
    ) -> Finding:
        read, decision, write = spans
        assert read is not None and write is not None
        check_at, guard_at, use_at = (_place(p) for p in places)
        chain: list[str] = []
        for place in places:
            chain += [step for step in (place.chain if place else ()) if step not in chain]
        why_not = f". Not cleared: {triage.gap}" if triage.gap and not triage.guard else ""
        return Finding(
            id=Finding.make_id(self.file, self.handler.qualname, pattern, read.start_line),
            handler=self.handler.qualname,
            route=self.route,
            pattern=pattern,
            read_site=read,
            decision_site=decision,
            write_site=write,
            guard_found=triage.guard,
            guard_partial=triage.partial,
            confidence=confidence,
            explanation=explanation + why_not,
            tables=tables,
            columns=columns,
            is_async=self.handler.is_async,
            suppressed=triage.guard is not None,
            suppression_reason=f"cleared by guard: {triage.guard}" if triage.guard else None,
            related_files=sorted({p.file for p in places if p} - {self.file, ""}),
            origin=_origin(places),
            check_at=check_at,
            guard_at=guard_at,
            use_at=use_at,
            call_chain=chain,
        )


def _place(at: Sited | None) -> Place | None:
    if at is None or not at.file:
        return None
    return Place(
        file=at.file,
        start_line=at.start,
        end_line=at.end,
        snippet=at.snippet,
        function=at.function,
        is_async=at.is_async,
    )


def _origin(places: list[Sited | None]) -> Origin | None:
    """One function in another file holding the read, the decision and the
    write. Anything split across functions has no single place to patch."""
    first = places[0]
    known = [p for p in places if p is not None]
    if first is None or places[2] is None or not first.foreign:
        return None
    if any(p.chain != first.chain for p in known):
        return None
    read, decision, write = (_place(p) for p in places)
    assert read is not None and write is not None
    return Origin(
        function=first.function,
        is_async=first.is_async,
        read_site=read,
        decision_site=decision,
        write_site=write,
    )


RuleFn = Callable[[RuleContext], list[Finding]]

_REGISTRY: dict[str, RuleFn] = {}


def register(name: str) -> Callable[[RuleFn], RuleFn]:
    def decorator(fn: RuleFn) -> RuleFn:
        if name in _REGISTRY:
            raise RuntimeError(f"duplicate rule registration: {name}")
        _REGISTRY[name] = fn
        return fn

    return decorator


def all_rules() -> dict[str, RuleFn]:
    return dict(_REGISTRY)


# -- shared predicates used by more than one rule ------------------------


def after(read: Site, write: Write) -> bool:
    """Does the write execute after the read?

    Visit order, never file order: a helper defined above the handler holds a
    write whose line number precedes the read it depends on.
    """
    return write.seq > read.seq


def linked(read: Site, write: Write, analysis: HandlerAnalysis) -> bool:
    """Does this write depend on that read?

    Either through taint (the write touches a name bound from the read) or
    through the same model appearing on both ends.
    """
    for name in write.tainted_names:
        taint = analysis.taints.get(name)
        if taint is not None and taint.origin is read:
            return True
    if read.models and write.models:
        return bool(set(read.models) & set(write.models))
    return False


def decision_between(read: Site, write: Write, analysis: HandlerAnalysis) -> Decision | None:
    """The decision on the path: after the read, before the write, same taint.

    A threshold wins, then a test of a column the write sets: in
    ``if seat is None: 404`` then ``if seat.booked_by: 409`` the second one is
    the guard, the first only loads the row.
    """
    best: Decision | None = None
    rank = -1
    for decision in analysis.decisions:
        # <=: in `if db.query(X).first():` the read IS the decision's test.
        if not (read.seq <= decision.seq < write.seq):
            continue
        for name in decision.tainted_names:
            taint = analysis.taints.get(name)
            if taint is not None and taint.origin is read:
                score = (
                    2
                    if decision.is_threshold
                    else int(bool(set(decision.columns) & set(write.columns)))
                )
                if score > rank or score == 2:
                    best, rank = decision, score
                break
    return best


def windows(ctx: RuleContext) -> Iterator[tuple[Site, Write]]:
    """Every write a request reaches after a read, in execution order."""
    for read in ctx.analysis.reads:
        for write in ctx.analysis.writes:
            if after(read, write):
                yield read, write


# -- synchronisation triage ----------------------------------------------

SERIALIZABLE_NO_RETRY = "serializable isolation, no retry wrapper"
OTHER_TABLE_GUARD = "a guard on a different table"
REPEATABLE = "repeatable read isolation"
UNCHECKED_VERSION = "a version predicate whose rowcount is never checked"

# What a partial guard leaves open. Each one caps the finding at medium.
_PARTIALS = {
    OTHER_TABLE_GUARD: "protects this window only if every writer of these rows "
    "takes that guard first",
    REPEATABLE: "aborts a second writer of the same row but not a rule that spans rows",
    UNCHECKED_VERSION: "drops the losing write while its request still reports success",
}


@dataclass
class Triage:
    """What the synchronisation on the path does for one window."""

    guard: str | None = None  # closes it: the candidate is suppressed
    partial: str | None = None  # helps, and is not enough
    gap: str | None = None  # looks like a guard, and why it is not one


def triage_window(ctx: RuleContext, read: Site, write: Write, decision: Decision | None) -> Triage:
    """Is this window closed, and by what?

    Judged per window, never per handler: a guard protects the check and the
    write it covers and nothing else in the same function.
    """
    gaps: list[Triage] = []
    for check in (_by_write, _by_row_lock, _by_unique_claim, _by_lock_block, _by_transaction):
        verdict = check(ctx, read, write, decision)
        if verdict.guard:
            return verdict
        gaps.append(verdict)
    return Triage(
        partial=next((g.partial for g in gaps if g.partial), None),
        gap=next((g.gap for g in gaps if g.gap), None),
    )


def _before(guard: tuple, point: tuple) -> bool:
    """Does the guard run no later than the statement at ``point``?"""
    statement = point[:-1]
    return guard[: len(statement)] <= statement


def _by_write(ctx: RuleContext, read: Site, write: Write, decision: Decision | None) -> Triage:
    """The write is safe on its own: conditional, versioned, or unique."""
    if write.pinned:
        if id(write.site) in ctx.analysis.checked:
            return Triage(GUARD_VERSION_CHECK)
        return Triage(partial=UNCHECKED_VERSION)
    if write.site is None:
        tables = ctx.tables_for(write.models)
        if tables and set(tables) <= ctx.versioned:
            return Triage(GUARD_VERSION_CHECK)
        return Triage()
    if write.site.construct in INSERTING and not (
        write.site.construct == "raw_write" and write.sets
    ):
        if decision is not None and decision.is_threshold:
            return Triage()  # uniqueness does not bound how many rows there are
        if GUARD_ON_CONFLICT in write.guards:
            return Triage(GUARD_ON_CONFLICT)
        return _by_unique_index(ctx, read, write, decision)
    if not write.sets or write.stale:
        return Triage()
    if write.tests & (write.sets | set(decision.columns if decision else ())):
        return Triage(GUARD_ATOMIC_EXPRESSION if write.atomic else GUARD_CONDITIONAL_UPDATE)
    if not write.atomic:
        return Triage()
    checked = set(decision.columns or read.columns) if decision else set()
    if decision is not None and not decision.is_existence and (not checked or checked & write.sets):
        return Triage(
            gap=(
                f"the UPDATE is atomic, but the check on {', '.join(sorted(write.sets))} runs "
                f"before it and its WHERE does not repeat it"
            )
        )
    return Triage(GUARD_ATOMIC_EXPRESSION)


INSERTING = frozenset({"insert", "orm_add", "orm_add_all", "raw_write", "upsert"})


def unique_on(ctx: RuleContext, models: list[str], keys: set[str]) -> bool | None:
    """Does a unique index stop two rows with the same ``keys``?

    None when nothing is known about the table, which is not evidence of a
    missing constraint. With no ``keys`` any natural unique key counts.
    """
    tables = [ctx.table_of_model.get(m, m.lower()) for m in models]
    for table in tables:
        for unique in ctx.unique_keys.get(table, []):
            covering = set(unique) - {"id", "pk"}
            if covering and (not keys or covering <= keys):
                return True
    return False if tables and set(tables) <= set(ctx.parents) else None


def _by_unique_index(
    ctx: RuleContext, read: Site, write: Write, decision: Decision | None
) -> Triage:
    keys = {c for c in read.columns if c not in {"id", "pk"}} or {
        c for c in (decision.columns if decision else ()) if c not in {"id", "pk"}
    }
    unique = unique_on(ctx, write.models or read.models, keys)
    if unique or (unique is None and ctx.analysis.integrity_guarded):
        return Triage(GUARD_UNIQUE_CONSTRAINT)
    if ctx.analysis.integrity_guarded:
        return Triage(
            gap="IntegrityError is caught, but no unique constraint on "
            f"{', '.join(sorted(keys)) or 'the looked-up key'} was found to raise it"
        )
    return Triage()


def _by_row_lock(ctx: RuleContext, read: Site, write: Write, decision: Decision | None) -> Triage:
    """A row lock protects the table it names, and what hangs off that row.

    ``SELECT ... FROM accounts FOR UPDATE`` does not make a check-then-write
    on ``items`` atomic. It does cover inserting children of the locked row. A
    lock whose table cannot be resolved gets the benefit of the doubt.
    """
    models = set(read.models) | set(write.models)
    point = (decision or write).seq
    holders = [
        (site, name, point)
        for site in ctx.analysis.guard_sites
        for name in sorted(site.guards & ROW_LOCKS)[:1]
    ]
    # An UPDATE holds its row until commit, so reading after one is reading
    # under a lock.
    holders += [
        (w.site, GUARD_ATOMIC_EXPRESSION if w.atomic else GUARD_CONDITIONAL_UPDATE, read.seq)
        for w in ctx.analysis.writes
        if w.site is not None and w.site.construct == "update" and w.models and w is not write
    ]
    other = late = False
    gap: str | None = None
    for site, name, deadline in holders:
        unknown = not models or not site.models
        covers = unknown or models & set(site.models) or _child_of(ctx, write, site)
        if covers and _before(site.seq, deadline):
            if _released(ctx, site.seq, write.seq):
                gap = "a commit in between releases the row lock before the write"
            elif name in ROW_LOCKS and _already_read(ctx, read, write, decision, site):
                gap = "the value was read before the row was locked, and not read again after"
            else:
                return Triage(name)
            continue
        if name in ROW_LOCKS:
            late, other = late or bool(covers), other or not covers
    if gap:
        return Triage(gap=gap)
    if late:
        return Triage(gap="the row lock is taken after the check it would have to cover")
    return Triage(partial=OTHER_TABLE_GUARD if other else None)


def _released(ctx: RuleContext, start: tuple, end: tuple) -> bool:
    """Does the transaction end between these two points?"""
    return any(start < release < end for release in ctx.analysis.releases)


def _already_read(
    ctx: RuleContext, read: Site, write: Write, decision: Decision | None, lock: Site
) -> bool:
    """Is the row locked only after the value the request goes on to use?

    Loading a row to see that it exists, then locking it, is fine. So is
    ``refresh(row, with_for_update=True)``, which reads it again in place.
    """
    if lock is read or not read.seq[:-1] < lock.seq[:-1] or lock.method == "refresh":
        return False
    if decision is not None and (decision.is_threshold or set(decision.columns) - {"id", "pk"}):
        return True
    taints = ctx.analysis.taints
    return write.derived and any(
        name in taints and taints[name].origin is read for name in write.tainted_names
    )


def _child_of(ctx: RuleContext, write: Write, locked: Site) -> bool:
    if write.site is None or write.site.construct not in INSERTING:
        return False
    tables = ctx.tables_for(write.models)
    parents = set(ctx.tables_for(locked.models))
    unknown = not tables or not parents or not set(tables) <= set(ctx.parents)
    return unknown or any(parents & set(ctx.parents[t].values()) for t in tables)


def _by_unique_claim(
    ctx: RuleContext, read: Site, write: Write, decision: Decision | None
) -> Triage:
    """A row inserted in the same transaction that only one request can insert.

    ``coupon.used = True`` beside ``add(Redemption(coupon_id=coupon.id))`` with
    a unique ``coupon_id``: the second commit fails and takes the flip with it.
    """
    tables = set(ctx.tables_for(read.models))
    for claim in ctx.analysis.writes:
        if claim.site is None or claim.site.construct not in INSERTING or claim is write:
            continue
        for table in ctx.tables_for(claim.models):
            for column, parent in ctx.parents.get(table, {}).items():
                if parent in tables and (column,) in ctx.unique_keys.get(table, []):
                    return Triage(GUARD_UNIQUE_CONSTRAINT)
    return Triage()


def _by_lock_block(ctx: RuleContext, read: Site, write: Write, decision: Decision | None) -> Triage:
    held = ctx.analysis.held
    common = held.get(read.seq, frozenset()) & held.get(write.seq, frozenset())
    if not common:
        return Triage()
    row = ctx.analysis.row_keys.get(id(read), set())
    keys = {block: ctx.analysis.lock_keys.get(block, set()) for block in common}
    common = frozenset(b for b in common if not row or not keys[b] or _overlap(keys[b], row))
    if not common:
        return Triage(
            gap=f"the lock is taken per {', '.join(sorted(set().union(*keys.values())))}, but "
            f"the row is picked by {', '.join(sorted(row))}, so two requests can hold "
            f"different locks for the same row"
        )
    commits = [c for c in ctx.analysis.commits if c > write.seq]
    if commits and not any(common & held.get(c, frozenset()) for c in commits):
        return Triage(gap="the lock is released before the transaction commits")
    return Triage(GUARD_LOCK)


def _overlap(left: set[str], right: set[str]) -> bool:
    """``body`` and ``body.user_id`` may be the same key; two fields are not."""
    return any(
        f"{a}.".startswith(f"{b}.") or f"{b}.".startswith(f"{a}.") for a in left for b in right
    )


def _by_transaction(
    ctx: RuleContext, read: Site, write: Write, decision: Decision | None
) -> Triage:
    """Advisory locks and isolation levels, which cover the whole transaction."""
    started = ctx.isolation | {
        g for s in ctx.analysis.guard_sites if _before(s.seq, read.seq) for g in s.guards
    }
    if GUARD_ADVISORY_LOCK in started:
        return Triage(GUARD_ADVISORY_LOCK)
    if _released(ctx, read.seq, write.seq):
        return Triage()  # the check and the write are two transactions
    if GUARD_SERIALIZABLE in started:
        # PostgreSQL aborts one of the two, so the data stays right either way.
        # Without a retry the loser gets a 500, which the note keeps visible.
        if ctx.analysis.has_retry_wrapper:
            return Triage("serializable+retry_wrapper")
        return Triage(GUARD_SERIALIZABLE, partial=SERIALIZABLE_NO_RETRY)
    return Triage(partial=REPEATABLE if GUARD_REPEATABLE_READ in started else None)


def base_confidence(
    ctx: RuleContext, read: Site, write: Write, decision: Decision | None, triage: Triage
) -> tuple[Confidence, str]:
    """Confidence policy from section 6.4, plus the sentence that explains it."""
    confidence, why = _base_confidence(ctx, read, write, decision)
    if triage.partial in _PARTIALS and confidence is Confidence.high:
        # A partial guard is still something on the path. Reporting it at high
        # would overstate what the scanner actually knows.
        return (
            Confidence.medium,
            f"{why}, but {triage.partial} is present, which {_PARTIALS[triage.partial]}",
        )
    return confidence, why


def _helpers_crossed(ctx: RuleContext, read: Site, write: Write, decision) -> list[Helper]:
    """The helpers that hold part of this window.

    Anything recorded inside a helper carries the seq of the call that entered
    it as a prefix, so a seq longer than (line, tie) means "not in the body".
    """
    by_call = {seq: key for key, seq in ctx.analysis.helper_call_seq.items()}
    found: list[Helper] = []
    for part in (read, decision, write):
        key = by_call.get(part.seq[:-2]) if part is not None and len(part.seq) > 2 else None
        if key is not None and ctx.analysis.helpers[key] not in found:
            found.append(ctx.analysis.helpers[key])
    return found


def _base_confidence(
    ctx: RuleContext, read: Site, write: Write, decision
) -> tuple[Confidence, str]:
    if ctx.analysis.dynamic_sql:
        return (
            Confidence.low,
            "SQL is constructed at runtime on this path, so the read and write "
            "targets could not be resolved statically.",
        )
    if ctx.analysis.unresolved:
        return Confidence.low, ctx.analysis.unresolved[0]
    # Per pair, not per handler: a `Depends(get_current_user)` that loads a row
    # must not demote an unrelated window that sits entirely in the body.
    crossed = [
        f"{h.name}()" + ("" if h.file == ctx.file else f" in {h.file}")
        for h in _helpers_crossed(ctx, read, write, decision)
    ]
    if crossed:
        return (
            Confidence.medium,
            f"part of this window is inside the helper {', '.join(crossed)} rather than "
            f"the handler body, so the link crosses a call boundary",
        )
    if write.kind == "helper_call":
        return (
            Confidence.medium,
            "the write happens inside a helper called from this handler, so the "
            "link between the read and the write crosses a call boundary",
        )
    if decision is None:
        return (
            Confidence.medium,
            "the value read here is written back with no decision in between, "
            "which is a blind overwrite of whatever another request stored",
        )
    return (
        Confidence.high,
        "the read, the decision, and the write are all in this handler with "
        "nothing on the path that prevents a second request entering the gap",
    )
