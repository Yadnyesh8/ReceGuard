"""Every object that crosses a module boundary.

Two invariants of this file, per spec section 5:

1. ``Invariant.check_sql`` returns rows ONLY on violation. One convention,
   enforced in one place (``synth.validate``).
2. ``Verdict.violated is False`` means "not reproduced under these conditions".
   It never means "safe". Every renderer must phrase it that way; there is a
   test asserting the word "safe" never appears in report output.

This module imports nothing from the rest of the project. That is enforced by
``tests/test_import_discipline.py``.
"""

from __future__ import annotations

import hashlib
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, computed_field

# --------------------------------------------------------------------------
# Enumerations
# --------------------------------------------------------------------------

Pattern = Literal[
    "lost_update",
    "oversell",
    "single_use",
    "duplicate_insert",
    "aggregate_limit",
    "async_shared_memory",
    "file_toctou",
]

InvariantKind = Literal[
    "non_negative",
    "conservation",
    "single_use",
    "duplicate_insert",
    "aggregate_limit",
]

HygieneRule = Literal[
    "missing_idempotency_key",
    "unsafe_idempotency_check",
    "missing_rate_limit",
    "missing_optimistic_concurrency",
    "unbounded_retry",
    "swallowed_serialization_failure",
]

Strategy = Literal[
    "atomic_update",
    "select_for_update",
    "insert_on_conflict",
    "advisory_lock",
    "optimistic_version",
    "serializable_retry",
    "asyncio_lock",
    "exclusive_create",
]

SyncStrategy = Literal["barrier", "last_byte", "single_packet"]
Mode = Literal["container", "inprocess"]
BugClass = Literal["db_toctou", "lost_update", "async_shared_memory", "file_toctou"]
# What a live verification concluded about one finding. FALSE_POSITIVE means
# the invariant held in every trial WITH the window widened; it is bounded
# evidence about this seed and concurrency, never a statement that code is safe.
Classification = Literal["CONFIRMED", "FALSE_POSITIVE", "INCONCLUSIVE"]
PatchStatus = Literal[
    "RESOLVED",
    "RESOLVED_WITH_PERF_WARNING",
    "STILL_VULNERABLE",
    "FUNCTIONAL_REGRESSION",
    "INCONCLUSIVE",
]


class Confidence(StrEnum):
    """How much of the read-decide-write window the scanner could actually resolve."""

    high = "high"  # read, decide, write all linked in one scope, no guard
    medium = "medium"  # write or guard crosses a call boundary
    low = "low"  # something unresolvable is in the path

    def rank(self) -> int:
        return {"high": 3, "medium": 2, "low": 1}[self.value]


# --------------------------------------------------------------------------
# Static analysis
# --------------------------------------------------------------------------


class CodeSpan(BaseModel):
    file: str
    start_line: int
    end_line: int
    snippet: str = ""

    def __str__(self) -> str:  # pragma: no cover - display helper
        return f"{self.file}:{self.start_line}"


class Origin(BaseModel):
    """The function that really holds a window reported at a call site."""

    function: str
    is_async: bool = True
    read_site: CodeSpan
    decision_site: CodeSpan | None = None
    write_site: CodeSpan


class Place(CodeSpan):
    """Where one end of a window really sits, and in which function."""

    function: str
    is_async: bool = True


# The guard of code that never awaits between its check and its write. The scanner
# names it, and the harness must not put an ``await`` there.
GUARD_NO_AWAIT = "no_await"


class Finding(BaseModel):
    """A static suspicion. Never a result. See ``Verdict`` for results."""

    id: str  # sha1(file + qualname + pattern)[:12], stable across runs
    handler: str  # "shop.routes.orders:create_order"
    route: str | None = None  # "POST /orders"
    pattern: Pattern
    read_site: CodeSpan
    decision_site: CodeSpan | None = None
    write_site: CodeSpan
    guard_found: str | None = None  # name of the guard detected, if any
    guard_partial: str | None = None  # "serializable isolation, no retry wrapper"
    confidence: Confidence
    explanation: str  # plain sentence; names what could not be resolved
    tables: list[str] = Field(default_factory=list)  # seeds the synthesizer
    columns: list[str] = Field(default_factory=list)
    is_async: bool = True
    suppressed: bool = False
    suppression_reason: str | None = None
    # Other files holding part of the window (a service module the handler
    # calls into). Editing one of them is a change to this finding.
    related_files: list[str] = Field(default_factory=list)
    # Set when the whole window sits in one function in another file: the
    # place a patch has to be made, as opposed to where the finding is shown.
    origin: Origin | None = None
    # The read, decision and write where they really are. ``*_site`` is where
    # they are reported: the handler-side call, for code in another file.
    check_at: Place | None = None
    guard_at: Place | None = None
    use_at: Place | None = None
    # "file:function" from the handler down to whatever holds each end.
    call_chain: list[str] = Field(default_factory=list)

    @property
    def files(self) -> set[str]:
        return {self.read_site.file, *self.related_files}

    @property
    def fingerprint(self) -> str:
        """The baseline key: stable across line shifts, distinct across handlers.

        ``id`` includes the read line so two same-named handlers never collide,
        but that makes it wrong for a baseline: editing a line above the handler
        changes the id and resurrects a finding somebody already accepted. The
        fingerprint drops the line and adds the route instead, which is what
        tells two same-named handlers apart without moving when the file does.
        """
        key = f"{self.read_site.file}|{self.handler}|{self.pattern}|{self.route or ''}"
        return hashlib.sha1(key.encode()).hexdigest()[:16]

    @staticmethod
    def make_id(file: str, qualname: str, pattern: str, read_line: int = 0) -> str:
        # read_line disambiguates two handlers that share a qualname (a name
        # reused in one module or across router files). Without it their ids
        # collide, and a colliding id means suppressing one suppresses both and
        # GitHub code scanning dedupes two real findings into one.
        return hashlib.sha1(f"{file}|{qualname}|{pattern}|{read_line}".encode()).hexdigest()[:12]


class CandidateFinding(BaseModel):
    """The flat check / guard / use view of a finding an agent or benchmark reads."""

    finding_id: str
    file_path: str
    function_name: str
    call_chain: list[str] = Field(default_factory=list)
    route: str | None
    http_method: str | None
    check_file: str = ""
    check_line: int
    guard_file: str | None = None
    guard_line: int | None
    use_file: str = ""
    use_line: int
    shared_resource: str
    bug_class: BugClass
    pattern: Pattern
    confidence: Confidence
    guard_found: str | None = None

    @classmethod
    def of(cls, finding: Finding) -> CandidateFinding:
        method, _, path = (finding.route or "").partition(" ")
        if finding.pattern in ("async_shared_memory", "file_toctou"):
            resource = finding.columns[0] if finding.columns else "?"
        else:
            table = finding.tables[0] if finding.tables else "?"
            resource = f"{table}.{','.join(finding.columns)}" if finding.columns else table
        bug_class: BugClass
        if finding.pattern in ("async_shared_memory", "file_toctou", "lost_update"):
            bug_class = finding.pattern
        else:
            bug_class = "db_toctou"
        check = finding.check_at or finding.read_site
        guard = finding.guard_at or finding.decision_site
        use = finding.use_at or finding.write_site
        return cls(
            finding_id=finding.id,
            file_path=finding.read_site.file,
            function_name=finding.handler.rsplit(":", 1)[-1].rsplit(".", 1)[-1],
            call_chain=finding.call_chain,
            route=path or None,
            http_method=method.upper() or None,
            check_file=check.file,
            check_line=check.start_line,
            guard_file=guard.file if guard else None,
            guard_line=guard.start_line if guard else None,
            use_file=use.file,
            use_line=use.start_line,
            shared_resource=resource,
            bug_class=bug_class,
            pattern=finding.pattern,
            confidence=finding.confidence,
            guard_found=finding.guard_found,
        )


class ScanResult(BaseModel):
    findings: list[Finding] = Field(default_factory=list)
    hygiene: list[HygieneFinding] = Field(default_factory=list)
    files_scanned: int = 0
    duration_s: float = 0.0
    suppressed: list[Finding] = Field(default_factory=list)
    # Candidates a recognised guard cleared (row lock, conditional UPDATE,
    # version check, unique constraint, lock, SERIALIZABLE). Kept, not dropped,
    # so the false positives the triage prevented can be counted.
    guarded: list[Finding] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def guarded_by(self) -> dict[str, list[str]]:
        """Guard name -> ids of the candidates it cleared."""
        out: dict[str, list[str]] = {}
        for finding in self.guarded:
            out.setdefault(finding.guard_found or "unknown", []).append(finding.id)
        return out


# --------------------------------------------------------------------------
# Invariant synthesis
# --------------------------------------------------------------------------


class Invariant(BaseModel):
    kind: InvariantKind
    table: str
    column: str | None = None
    predicate: str  # "items.stock >= 0", for humans
    check_sql: str  # MUST return zero rows when the invariant holds
    params: dict = Field(default_factory=dict)
    source: Literal["config", "spec", "schema"]
    derivation: str  # the sentence, constraint, or config line it came from
    critic_note: str | None = None


# --------------------------------------------------------------------------
# Dynamic verification
# --------------------------------------------------------------------------


class Timings(BaseModel):
    """Where the wall clock went, in milliseconds. None: that step did not run."""

    upload_ms: float | None = None  # first sync: hash, pack, send, store
    delta_sync_ms: float | None = None  # later syncs: only what changed
    static_ms: float | None = None
    sandbox_boot_ms: float | None = None  # copy, widen and start the app, all trials
    dynamic_ms: float | None = None  # reset, burst and check, all trials


class TrialRecord(BaseModel):
    index: int
    concurrency: int
    status_codes: list[int] = Field(default_factory=list)
    arrival_spread_ms: float = 0.0  # max minus min server receive time, when measurable
    final_state: dict = Field(default_factory=dict)
    # Live mode: per table the burst changed, its row count and the rows that
    # went and came, read from PostgreSQL right before and right after it.
    state_diff: dict = Field(default_factory=dict)
    violated: bool = False
    error: str | None = None
    duration_s: float = 0.0
    sandbox_boot_ms: float = 0.0

    @property
    def successes(self) -> int:
        return sum(1 for code in self.status_codes if 200 <= code < 300)

    @property
    def usable(self) -> bool:
        """A trial where every request 5xx'd proves nothing and is excluded."""
        if self.error is not None:
            return False
        if not self.status_codes:
            return False
        return any(code < 500 for code in self.status_codes)


class Verdict(BaseModel):
    finding_id: str
    target_id: str
    invariant: Invariant
    violated: bool
    violating_trials: int
    total_trials: int
    usable_trials: int = 0
    reproduction_rate: float = 0.0
    ci95: tuple[float, float] = (0.0, 0.0)  # Wilson interval, reported not asserted
    amplified: bool = False
    amplify_ms: int = 0
    sync: SyncStrategy = "barrier"
    concurrency: int = 0
    mode: Mode | Literal["live"] = "inprocess"
    duration_s: float = 0.0
    trials: list[TrialRecord] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    classification: Classification | None = None  # set by live verification
    timings: Timings = Field(default_factory=Timings)

    def summary(self) -> str:
        """The only sentence allowed to describe a verdict. Never says 'safe'."""
        if self.violated:
            return (
                f"invariant violated in {self.violating_trials} of {self.usable_trials} "
                f"usable trials ({self.reproduction_rate:.0%})"
            )
        return (
            f"not reproduced in {self.usable_trials} trials at concurrency "
            f"{self.concurrency} ({self.mode} mode"
            f"{', amplified' if self.amplified else ''})"
        )


# --------------------------------------------------------------------------
# Remediation
# --------------------------------------------------------------------------


class Migration(BaseModel):
    kind: Literal["unique_index", "check_constraint", "version_column"]
    statement: str  # raw SQL
    alembic: str  # equivalent op.* call


class StrategyOption(BaseModel):
    """One way to close a window, ranked against the others that also fit.

    Rank 1 is the strategy the diff implements. The rest are what a reviewer
    could choose instead, with what each costs, so the choice is visible
    rather than buried in the table.
    """

    rank: int
    strategy: Strategy
    cost: str  # what it costs at runtime or in the schema
    prefer_when: str  # the situation where this one beats the rank-1 pick
    needs_migration: bool = False
    remediation: str = ""  # the technique's usual name, e.g. pessimistic_row_lock
    latency: str = ""  # what one request pays for it
    example: str = ""  # the idiom, with the names this finding uses where known


class Patch(BaseModel):
    finding_id: str
    strategy: Strategy
    diff: str  # unified diff; never written without --apply
    rationale: str
    alternatives: list[StrategyOption] = Field(default_factory=list)
    migration: Migration | None = None
    reverified: Verdict | None = None
    test_suite_passed: bool | None = None
    applied: bool = False
    notes: list[str] = Field(default_factory=list)


class Proof(BaseModel):
    """What a CONFIRMED finding hands an agent: where, what broke, how to fix it."""

    finding: CandidateFinding
    check_line: int
    guard_line: int | None = None
    use_line: int
    call_chain: list[str] = Field(default_factory=list)
    check_snippet: str = ""
    guard_snippet: str | None = None
    use_snippet: str = ""
    http_status_counts: dict[str, int] = Field(default_factory=dict)
    violated_invariant: str
    expected_state: str
    actual_state: dict = Field(default_factory=dict)
    state_diff: dict = Field(default_factory=dict)
    remediations: list[StrategyOption] = Field(default_factory=list)


class PerfSample(BaseModel):
    """One version of the code under the target's requests, with no delay added."""

    sequential: list[int] = Field(default_factory=list)  # status codes, one at a time
    concurrency: int = 0
    requests: int = 0
    succeeded: int = 0
    throughput_rps: float = 0.0
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    # The burst used ``perf_payload``, so its requests touch unrelated rows or
    # keys. Without it they contend for one, where even a row lock must queue.
    distinct_keys: bool = False


class PerfCheck(BaseModel):
    before: PerfSample | None = None
    after: PerfSample
    # The worse of p95 after/before and req/s before/after. 1.0 is no change.
    perf_overhead_ratio: float | None = None
    # Requests for unrelated keys waited for each other inside the guard.
    serialized: bool | None = None
    detail: str = ""


class Gate(BaseModel):
    name: Literal["static", "invariant", "quality"]
    passed: bool
    detail: str


class PatchCheck(BaseModel):
    """The closed loop after an agent edits code. RESOLVED needs every gate."""

    finding_id: str
    target_id: str
    status: PatchStatus
    static_clear: bool
    remaining: list[CandidateFinding] = Field(default_factory=list)
    guards: list[str] = Field(default_factory=list)  # what now protects the route
    gates: list[Gate] = Field(default_factory=list)  # in order; stops at a failure
    sanity_status: int | None = None
    verdicts: list[Verdict] = Field(default_factory=list)
    perf: PerfCheck | None = None
    detail: str = ""


class HygieneFinding(BaseModel):
    id: str
    route: str
    rule: HygieneRule
    severity: Literal["high", "medium", "low"]
    explanation: str
    remediation_available: bool = False
    span: CodeSpan | None = None

    @staticmethod
    def make_id(file: str, route: str, rule: str) -> str:
        return hashlib.sha1(f"{file}|{route}|{rule}".encode()).hexdigest()[:12]


class RunArtifact(BaseModel):
    """What ``.raceguard/runs/<id>/` records. Bug reports become 'attach this'."""

    run_id: str
    started_at: str
    tool_version: str
    command: str
    scan: ScanResult | None = None
    invariants: dict[str, Invariant] = Field(default_factory=dict)
    verdicts: list[Verdict] = Field(default_factory=list)
    patches: list[Patch] = Field(default_factory=list)
    governor: dict = Field(default_factory=dict)
    exit_code: int = 0


ScanResult.model_rebuild()
