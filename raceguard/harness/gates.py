"""The closed loop after a code change: three gates, and RESOLVED needs all of them.

1. **static**: a rescan reports nothing on the route and recognises a guard
   there. An empty report alone is not enough: code the scanner cannot read
   also reports nothing.
2. **invariant**: concurrent bursts at natural timing, and again with the delay
   placed in the window that is left or inside the guard that closed it.
3. **quality**: valid requests still succeed, and requests for unrelated keys
   do not queue behind each other.

Quality is measured on real requests with no delay added. The one exception is
the serialization probe, whose delay makes a lock shared by unrelated keys cost
``concurrency`` delays instead of one, which no amount of timing noise hides.
"""

from __future__ import annotations

import asyncio
import statistics

import httpx

from ..config import Config, Target
from ..contracts import (
    GUARD_NO_AWAIT,
    CandidateFinding,
    Finding,
    Gate,
    Invariant,
    PatchCheck,
    PatchStatus,
    PerfCheck,
    PerfSample,
)
from ..errors import InfrastructureError, TargetConfigError
from .fire import FireResult, fire_barrier
from .sandbox import (
    DEFAULT_CONCURRENCY,
    DEFAULT_DELAY_MS,
    DEFAULT_RUNS,
    booted,
    requests_for,
    reset,
    sandbox_copy,
    verify_live,
    widen,
)

ROUNDS = 5
# The same code measured twice stays within 1.1x on an idle machine and 1.5x on a
# loaded one, so below this the difference may be noise.
PERF_WARNING_RATIO = 2.0
REMEASURE = 2  # extra timing runs before a slow result counts


def _ok(code: int) -> bool:
    return 200 <= code < 300


def _perf_target(target: Target) -> Target:
    if target.perf_payload is None:
        return target
    return target.model_copy(update={"payload": target.perf_payload})


def _client(base: str, concurrency: int) -> httpx.AsyncClient:
    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)
    return httpx.AsyncClient(base_url=base, limits=limits, timeout=30)


def measure(config: Config, target: Target, *, concurrency: int | None = None) -> PerfSample:
    """The target's requests one at a time, then ``ROUNDS`` timed bursts."""
    n = concurrency or target.concurrency or DEFAULT_CONCURRENCY
    sample = PerfSample(concurrency=n, distinct_keys=target.perf_payload is not None)

    async def run(base: str, app_root) -> None:
        async with _client(base, n) as client:
            await reset(client, config, app_root)
            for r in requests_for(target, n):
                answer = await client.request(r.method, r.path, json=r.payload, headers=r.headers)
                sample.sequential.append(answer.status_code)
            if not _ok(sample.sequential[0]):
                return
            bursts: list[FireResult] = []
            for _ in range(ROUNDS + 1):
                await reset(client, config, app_root)
                bursts.append(await fire_barrier(client, requests_for(_perf_target(target), n)))
            timed = bursts[1:]  # the first one also pays for opening the pools
            latencies = [ms for b in timed for ms in b.latencies_ms]
            sample.requests = sum(len(b.status_codes) for b in timed)
            sample.succeeded = sum(_ok(c) for b in timed for c in b.status_codes)
            if len(latencies) < 2:
                raise InfrastructureError(f"the timed bursts got no answer: {timed[0].errors[:2]}")
            cuts = statistics.quantiles(latencies, n=100, method="inclusive")
            sample.p50_ms, sample.p95_ms = round(cuts[49], 2), round(cuts[94], 2)
            sample.throughput_rps = round(sample.requests / sum(b.burst_s for b in timed), 1)

    with sandbox_copy(config.root) as app_root, booted(config, app_root) as base:
        asyncio.run(_guarded(run(base, app_root)))
    return sample


async def _guarded(work) -> None:
    try:
        await work
    except httpx.HTTPError as exc:
        raise InfrastructureError(f"the app stopped answering: {exc!r}") from exc


def serialized(
    config: Config, target: Target, finding: Finding, *, delay_ms: int, concurrency: int
) -> bool | None:
    """Do requests for unrelated keys wait for each other inside this guard?

    None when it cannot be told: no ``perf_payload``, nowhere to put the delay,
    or a delay that would itself stop the event loop.
    """
    use = finding.use_at
    if target.perf_payload is None or delay_ms <= 0 or use is None:
        return None
    took: list[float] = []

    async def run(base: str, app_root) -> None:
        async with _client(base, concurrency) as client:
            await asyncio.gather(*(client.get(config.app.health_path) for _ in range(concurrency)))
            await reset(client, config, app_root)
            burst = await fire_barrier(client, requests_for(_perf_target(target), concurrency))
            took.append(burst.burst_s * 1000)

    with sandbox_copy(config.root) as app_root:
        place = widen(finding, app_root, delay_ms)
        blocks_loop = finding.is_async and not use.is_async
        if place is None or (blocks_loop and place == (use.file, use.function, use.start_line)):
            return None
        with booted(config, app_root) as base:
            asyncio.run(_guarded(run(base, app_root)))
    return took[0] >= delay_ms * concurrency / 2


def compare(before: PerfSample | None, after: PerfSample, queued: bool | None) -> PerfCheck:
    check = PerfCheck(before=before, after=after, serialized=queued)
    numbers = f"{after.throughput_rps} req/s, p50 {after.p50_ms} ms, p95 {after.p95_ms} ms"
    notes = [numbers]
    if before is None:
        notes.append(
            "no measurement of the unpatched code; run verify_finding before the change to get one"
        )
    elif (before.concurrency, before.distinct_keys) != (after.concurrency, after.distinct_keys):
        notes.append("measured with other requests before the change, so not compared")
    elif before.p95_ms and after.throughput_rps:
        ratio = max(after.p95_ms / before.p95_ms, before.throughput_rps / after.throughput_rps)
        check.perf_overhead_ratio = round(ratio, 2)
        notes.append(f"{ratio:.2f}x the unpatched cost")
    if queued:
        notes.append("requests for unrelated keys queue behind one lock; lock per row or key")
    elif not after.distinct_keys:
        notes.append(
            "every request hit the same key, so a lock shared by all keys cannot be ruled out; "
            "set perf_payload on the target"
        )
    check.detail = "; ".join(notes)
    return check


def _lost_requests(before: PerfSample | None, after: PerfSample) -> str | None:
    """A valid request the patched code turns away, or None."""
    first = after.sequential[0]
    if not _ok(first):
        return f"a valid request no longer succeeds: it returned {first}"
    if before is None:
        return None
    for i, (was, now) in enumerate(zip(before.sequential, after.sequential, strict=False), 1):
        if _ok(was) and not _ok(now):
            return f"request {i} of a one-at-a-time run returned {was} before and {now} now"
    same = (before.concurrency, before.distinct_keys) == (after.concurrency, after.distinct_keys)
    if same and after.distinct_keys and after.succeeded < before.succeeded:
        return (
            f"{after.succeeded} of {after.requests} concurrent requests for unrelated keys "
            f"succeeded, {before.succeeded} did before"
        )
    return None


def verify_patch(
    config: Config,
    target: Target,
    remaining: list[Finding],
    guarded: list[Finding],
    sql: Invariant | None,
    *,
    before: PerfSample | None = None,
    delay_ms: int = DEFAULT_DELAY_MS,
    runs: int = DEFAULT_RUNS,
    concurrency: int | None = None,
) -> PatchCheck:
    """``remaining`` and ``guarded`` are what a fresh scan of the patched code
    reports and clears on the target's route; ``before`` is ``measure`` on the
    unpatched code."""
    n = concurrency or target.concurrency or DEFAULT_CONCURRENCY
    guards = sorted({f.guard_found for f in guarded if f.guard_found})
    check = PatchCheck(
        finding_id=remaining[0].id if remaining else (target.finding_id or ""),
        target_id=target.id,
        status="INCONCLUSIVE",
        static_clear=not remaining,
        remaining=[CandidateFinding.of(f) for f in remaining],
        guards=guards,
    )

    def gate(name, passed: bool, detail: str) -> bool:
        check.gates.append(Gate(name=name, passed=passed, detail=detail))
        return passed

    def close(status: PatchStatus) -> PatchCheck:
        failed = [g.detail for g in check.gates if not g.passed]
        check.status = status
        check.detail = "; ".join(failed or [g.detail for g in check.gates])
        return check

    if remaining:
        static = "no recognised guard covers the window yet: " + ", ".join(
            f"{c.pattern} at {c.check_file}:{c.check_line}" for c in check.remaining
        )
    elif guards:
        static = "guard recognised: " + ", ".join(guards)
    else:
        static = "the race is no longer reported, but no guard was recognised on this route either"
    gate("static", bool(guards) and not remaining, static)

    # Quality's functional half runs first: a patch that turns valid requests
    # away also holds every invariant, and would look like a fix.
    try:
        after = measure(config, target, concurrency=n)
    except (InfrastructureError, TargetConfigError) as exc:
        gate("quality", False, f"a valid request no longer succeeds: {exc.render()}")
        return close("FUNCTIONAL_REGRESSION")
    check.sanity_status = after.sequential[0]
    lost = _lost_requests(before, after)
    if lost:
        check.perf = PerfCheck(before=before, after=after, detail=lost)
        gate("quality", False, lost)
        return close("FUNCTIONAL_REGRESSION")

    # ponytail: one window is widened, the first reported or else the first
    # guarded. Widen each in turn if a route ever holds several races.
    by_await = [f for f in guarded if f.guard_found == GUARD_NO_AWAIT]
    others = [f for f in guarded if f.guard_found != GUARD_NO_AWAIT]
    window = next(iter([*remaining, *others, *by_await]), None)
    delays = [0, delay_ms] if window is not None and delay_ms > 0 else [0]
    for ms in delays:
        check.verdicts.append(
            verify_live(
                config, target, window if ms else None, sql,
                delay_ms=ms, runs=runs, concurrency=n,
            )
        )  # fmt: skip
    broken = [v for v in check.verdicts if v.classification == "CONFIRMED"]
    unclear = [v for v in check.verdicts if v.classification == "INCONCLUSIVE"]
    said = [f"{v.notes[0]} (delay {v.amplify_ms} ms)" for v in broken or unclear]
    held = f"the invariant held in every trial at delay {' and '.join(map(str, delays))} ms"
    gate("invariant", not said, "; ".join(said) or held)
    if broken or remaining:
        return close("STILL_VULNERABLE")
    if unclear or not guards:
        return close("INCONCLUSIVE")

    assert window is not None
    queued = None
    if window.guard_found != GUARD_NO_AWAIT:  # a delay there queues everyone by design
        try:
            queued = serialized(config, target, window, delay_ms=delay_ms, concurrency=n)
        except (InfrastructureError, TargetConfigError):
            pass
    check.perf = compare(before, after, queued)
    for _ in range(REMEASURE):
        ratio = check.perf.perf_overhead_ratio
        if ratio is None or ratio < PERF_WARNING_RATIO:
            break
        # Other work on the machine only ever makes a run slower, so keep the best.
        again = compare(before, measure(config, target, concurrency=n), queued)
        if (again.perf_overhead_ratio or ratio) < ratio:
            check.perf = again
    slow = bool(queued) or (check.perf.perf_overhead_ratio or 0) >= PERF_WARNING_RATIO
    gate("quality", not slow, check.perf.detail)
    return close("RESOLVED_WITH_PERF_WARNING" if slow else "RESOLVED")
