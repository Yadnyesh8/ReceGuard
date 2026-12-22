"""The tools. The first line of every description states the cost, because
that description is what a model reads when deciding whether to call it.

Every tool returns a Pydantic model or a ``ToolError``; nothing raises across
the protocol boundary, so a host never sees a stack trace and an agent always
gets a hint it can act on. Nothing here writes to the project tree, except
export_findings, which writes only the predictions file it is given (by
default under .raceguard/).

``@tool`` tools also run against uploaded code: see workspaces.py. The two on
plain ``@mcp.tool`` do not. get_run reads artifacts that are never uploaded, and
verify_handler imports the app into this process, next to the server's tokens and
everyone else's workspaces; verify_finding runs it in a process of its own.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from ..config import load_config
from ..contracts import (
    CandidateFinding,
    Confidence,
    Finding,
    Patch,
    PerfSample,
    Proof,
    ScanResult,
    Timings,
    Verdict,
)
from ..errors import RaceGuardError
from .budget import VERIFY_SCOPE, current_client, current_scopes
from .runtime import Runtime
from .sandbox import SandboxViolation
from .workspaces import ToolError, cloud_tools, write_predictions

log = logging.getLogger("raceguard.mcp.tools")

READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
VERIFY = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
)


# --------------------------------------------------------------------------
# Structured results
# --------------------------------------------------------------------------


class AnalyzeResult(BaseModel):
    findings: list[dict] = Field(default_factory=list)
    # The same findings as flat check / guard / use records, and the candidates
    # a recognised guard cleared (counted, so a false positive avoided is visible).
    candidates: list[CandidateFinding] = Field(default_factory=list)
    guarded: list[CandidateFinding] = Field(default_factory=list)
    files_scanned: int = 0
    duration_s: float = 0.0
    timings: Timings = Field(default_factory=Timings)
    summary: str = ""
    root: str = ""
    note: str = (
        "A finding is a static suspicion, not a result. Call verify_handler to "
        "find out whether it reproduces, and note that no finding does not mean "
        "the code is correct."
    )


class VerifyResult(BaseModel):
    verdict: dict | None = None
    summary: str = ""
    # Promoted out of verdict.notes: a warning here means "not reproduced" is
    # probably a false negative rather than good news. Read it before acting.
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
    retry_after_s: int | None = None
    note: str = (
        "One violating trial is a proof of the defect. Zero violating trials is "
        "evidence bounded by the trial count, seed, concurrency, mode and "
        "amplification setting; it is not a proof of correctness."
    )


class LiveResult(BaseModel):
    classification: str | None = None  # CONFIRMED | FALSE_POSITIVE | INCONCLUSIVE
    summary: str = ""
    proof: Proof | None = None
    perf: PerfSample | None = None  # what verify_patch compares the fix against
    verdict: dict | None = None
    timings: Timings | None = None
    error: str | None = None
    code: str | None = None
    retry_after_s: int | None = None
    note: str = (
        "FALSE_POSITIVE means the invariant held in every trial with the window "
        "widened, for this seed and concurrency; it is not a proof of correctness."
    )


class PatchResult(BaseModel):
    # RESOLVED | RESOLVED_WITH_PERF_WARNING | STILL_VULNERABLE |
    # FUNCTIONAL_REGRESSION | INCONCLUSIVE
    status: str | None = None
    detail: str = ""
    check: dict | None = None
    timings: Timings | None = None
    error: str | None = None
    code: str | None = None
    retry_after_s: int | None = None


class ExportResult(BaseModel):
    path: str = ""
    count: int = 0
    confirmed: int = 0
    predictions: dict = Field(default_factory=dict)
    error: str | None = None
    code: str | None = None


class HygieneResult(BaseModel):
    findings: list[dict] = Field(default_factory=list)
    count: int = 0


class TargetsResult(BaseModel):
    config_path: str | None = None
    targets: list[dict] = Field(default_factory=list)
    note: str = "Target ids are what verify_handler takes."


class RunResult(BaseModel):
    run_id: str
    files: dict[str, object] = Field(default_factory=dict)


class DoctorResult(BaseModel):
    checks: list[dict] = Field(default_factory=list)
    ok: bool = True
    project_root: str = ""
    verify_enabled: bool = True


# --------------------------------------------------------------------------


def register(mcp, runtime: Runtime) -> None:
    settings = runtime.settings
    budget = runtime.budget
    metrics = runtime.metrics

    tool = cloud_tools(mcp, runtime)

    def _sandboxed(path: str | None) -> Path | ToolError:
        try:
            return runtime.sandbox.resolve(path)
        except SandboxViolation as exc:
            return ToolError(
                error=str(exc),
                hint="use paths relative to the uploaded project root"
                if runtime.sandbox.uploaded
                else f"paths must stay inside {runtime.sandbox.root}; start the server with "
                f"--project-root to change it",
            )
        except OSError as exc:
            return ToolError(error=f"cannot resolve {path!r}: {exc}")

    def _scan(path: Path) -> ScanResult:
        from ..scanner import ScanOptions
        from ..scanner import scan as run_scan
        from ..scanner.suppress import suppressions_from

        root = runtime.sandbox.anchor(path)
        cache = root / ".raceguard" / "cache"
        if runtime.sandbox.uploaded:
            cache = runtime.sandbox.root.parent / "cache"
        config_path = runtime.sandbox.find_config(root)
        try:
            config = load_config(str(config_path)) if config_path else None
        except RaceGuardError:
            config = None  # a broken config must not stop a read-only scan
        return run_scan(
            [str(path)],
            ScanOptions(
                min_confidence=Confidence.low,
                cache_dir=cache if _writable(cache) else None,
                root=root,
                config_suppressions=suppressions_from(config),
            ),
        )

    def _admit(tool: str, key: str) -> tuple[str, str, int | None] | None:
        """(error, summary, retry_after_s) when an expensive tool must not run."""
        if not settings.verify_enabled:
            metrics.observe_call(tool, "disabled")
            return f"{tool} is disabled on this server", "refused: disabled", None
        # Only bearer tokens carry scopes. stdio is the user's own process, and
        # anonymous HTTP has its auth at the proxy in front of it.
        if settings.transport == "http" and settings.tokens:
            if VERIFY_SCOPE not in current_scopes.get():
                metrics.observe_call(tool, "forbidden")
                return (
                    f"this token lacks the {VERIFY_SCOPE!r} scope. {tool} runs the "
                    f"project's code; add :{VERIFY_SCOPE} to the token's entry in "
                    f"RACEGUARD_MCP_TOKENS, or run `raceguard verify` from a terminal.",
                    "refused: scope",
                    None,
                )
        refusal = budget.check(current_client.get(), key)
        if refusal:
            metrics.observe_call(tool, "refused")
            return refusal.reason, "refused: budget", refusal.retry_after_s
        return None

    def _live_inputs(path: str, finding_id: str | None, target_id: str | None):
        """(config, target, finding or None, sql invariant, fresh scan) or a ToolError."""
        from ..synth import from_config

        resolved = _sandboxed(path)
        if isinstance(resolved, ToolError):
            return resolved
        root = runtime.sandbox.anchor(resolved)
        config_path = runtime.sandbox.find_config(root)
        if config_path is None:
            return ToolError(
                error=f"no raceguard.yaml under {root}",
                hint="live verification needs app.module, app.reset and a target per route",
            )
        try:
            config = load_config(str(config_path))
        except RaceGuardError as exc:
            return ToolError(error=exc.message, hint=exc.hint)
        if runtime.sandbox.uploaded:
            config.app.python = None  # names an interpreter on the sender's machine
        result = _scan(root)
        finding = next((f for f in result.findings if f.id == finding_id), None)
        target = None
        try:
            if target_id:
                target = config.target(target_id)
            elif finding_id:
                target = next((t for t in config.targets if t.finding_id == finding_id), None)
                if target is None and finding is not None:
                    target = next((t for t in config.targets if t.serves(finding.route)), None)
        except RaceGuardError as exc:
            return ToolError(error=exc.message, hint=exc.hint)
        if target is None or not target.route:
            return ToolError(
                error=f"no single-route target in {config_path} for {finding_id or target_id!r}",
                hint="add a target whose route is the finding's route, or pass target_id",
            )
        return config, target, finding, from_config(target), result

    # -- cheap ---------------------------------------------------------

    @tool(READ_ONLY)
    def analyze_handler(path: str = ".") -> AnalyzeResult | ToolError:
        """CHEAP (milliseconds, no Docker): static scan for read-modify-write windows.

        Safe to call on every file save. Reports where a handler reads shared
        state, decides on it, and writes it back with nothing preventing a
        concurrent request entering the gap. Findings are suspicions; use
        verify_handler to learn whether one actually reproduces.
        """
        resolved = _sandboxed(path)
        if isinstance(resolved, ToolError):
            metrics.observe_call("analyze_handler", "refused")
            return resolved
        try:
            result = _scan(resolved)
        except RaceGuardError as exc:
            metrics.observe_call("analyze_handler", "error")
            return ToolError(error=exc.message, hint=exc.hint)
        metrics.observe_call("analyze_handler", "ok")
        counts: dict[str, int] = {}
        for finding in result.findings:
            counts[finding.confidence.value] = counts.get(finding.confidence.value, 0) + 1
        summary = (
            ", ".join(f"{count} {level}" for level, count in sorted(counts.items()))
            or "no read-modify-write windows matched"
        )
        return AnalyzeResult(
            findings=[f.model_dump(mode="json") for f in result.findings],
            candidates=[CandidateFinding.of(f) for f in result.findings],
            guarded=[CandidateFinding.of(f) for f in result.guarded],
            files_scanned=result.files_scanned,
            duration_s=result.duration_s,
            timings=Timings(static_ms=result.duration_s * 1000),
            summary=summary,
            root=str(runtime.sandbox.anchor(resolved)),
        )

    @tool(READ_ONLY)
    def check_hygiene(path: str = ".") -> HygieneResult | ToolError:
        """CHEAP (milliseconds, no Docker): idempotency, rate limiting, and
        optimistic concurrency checks, one layer up from the SQL.

        Includes the check-then-act race inside an idempotency implementation
        itself: looking the key up, doing the work, then storing the key means
        two concurrent replays both miss the lookup and both proceed.
        """
        from ..hygiene import check

        resolved = _sandboxed(path)
        if isinstance(resolved, ToolError):
            metrics.observe_call("check_hygiene", "refused")
            return resolved
        findings = check([str(resolved)], root=runtime.sandbox.anchor(resolved))
        metrics.observe_call("check_hygiene", "ok")
        return HygieneResult(
            findings=[f.model_dump(mode="json") for f in findings], count=len(findings)
        )

    @tool(READ_ONLY)
    def get_finding(finding_id: str, path: str = ".") -> dict | ToolError:
        """CHEAP (milliseconds): one finding by id from a fresh scan of the project.

        Ids are stable across runs for unchanged code, so an id from an earlier
        analyze_handler call can be looked up here.
        """
        resolved = _sandboxed(path)
        if isinstance(resolved, ToolError):
            return resolved
        result = _scan(runtime.sandbox.anchor(resolved))
        finding = next((f for f in result.findings if f.id == finding_id), None)
        metrics.observe_call("get_finding", "ok" if finding else "missing")
        if finding is None:
            return ToolError(
                error=f"no finding with id {finding_id!r} under {runtime.sandbox.anchor(resolved)}",
                hint="run analyze_handler and use an id from its output",
            )
        return finding.model_dump(mode="json")

    @tool(READ_ONLY)
    def list_targets(config_path: str | None = None) -> TargetsResult | ToolError:
        """CHEAP (milliseconds): the targets in raceguard.yaml, with their routes
        and invariants, redacted. These ids are what verify_handler takes."""
        resolved = _sandboxed(config_path) if config_path else None
        if isinstance(resolved, ToolError):
            return resolved
        found = resolved if resolved else runtime.sandbox.find_config()
        if found is None or not Path(found).is_file():
            metrics.observe_call("list_targets", "missing")
            return ToolError(
                error=f"no raceguard.yaml found under {runtime.sandbox.root}",
                hint="run `raceguard init` to generate one from a scan",
            )
        try:
            config = load_config(str(found))
        except RaceGuardError as exc:
            metrics.observe_call("list_targets", "error")
            return ToolError(error=exc.message, hint=exc.hint)
        metrics.observe_call("list_targets", "ok")
        redacted = config.redacted()
        return TargetsResult(config_path=str(found), targets=list(redacted.get("targets", [])))

    @tool(READ_ONLY)
    def suggest_fix(
        finding_id: str, path: str = ".", strategy: str | None = None
    ) -> dict | ToolError:
        """CHEAP (milliseconds): returns an unapplied unified diff plus a rationale.

        `alternatives` ranks every strategy that closes the window, each with
        its cost and when to prefer it. Pass one as `strategy` to get that
        rewrite instead of the decision table's pick.

        Never writes to disk. The strategy is chosen by a decision table and the
        transformation is done by libcst, so the emitted code is mechanical and
        reviewable. When a strategy needs a schema change the migration travels
        with the patch, and the code change alone is not a fix. Apply it with
        `raceguard fix --apply` from a terminal, which reverifies and runs your
        tests before keeping anything.
        """
        from ..patch import propose
        from ..synth import from_config

        resolved = _sandboxed(path)
        if isinstance(resolved, ToolError):
            metrics.observe_call("suggest_fix", "refused")
            return resolved
        root = runtime.sandbox.anchor(resolved)
        result = _scan(root)
        finding = next((f for f in result.findings if f.id == finding_id), None)
        if finding is None:
            metrics.observe_call("suggest_fix", "missing")
            return ToolError(
                error=f"no finding with id {finding_id!r} under {root}",
                hint="run analyze_handler first and use an id from its output",
            )
        invariant = None
        config_path = runtime.sandbox.find_config(root)
        if config_path is not None:
            try:
                config = load_config(str(config_path))
                by_table = {
                    t.invariant.table: from_config(t) for t in config.targets if t.invariant
                }
                invariant = next((by_table.get(t) for t in finding.tables if t in by_table), None)
            except RaceGuardError:
                invariant = None
        try:
            patch: Patch = propose(finding, invariant, root=root, strategy=strategy)  # type: ignore[arg-type]
        except RaceGuardError as exc:
            metrics.observe_call("suggest_fix", "error")
            return ToolError(error=exc.message, hint=exc.hint)
        metrics.observe_call("suggest_fix", "ok")
        return patch.model_dump(mode="json")

    @mcp.tool(annotations=READ_ONLY)
    def get_run(run_id: str, path: str = ".") -> RunResult | ToolError:
        """CHEAP (milliseconds): the artifacts a previous CLI run recorded under
        .raceguard/runs/, by run id or its full folder name."""
        import json

        resolved = _sandboxed(path)
        if isinstance(resolved, ToolError):
            return resolved
        try:
            runs = runtime.sandbox.resolve(runtime.sandbox.anchor(resolved) / ".raceguard" / "runs")
        except SandboxViolation as exc:
            return ToolError(error=str(exc))
        match = next(
            (
                d
                for d in sorted(runs.glob("*"))
                if d.is_dir() and (d.name == run_id or d.name.endswith(run_id))
            ),
            None,
        )
        if match is None:
            metrics.observe_call("get_run", "missing")
            return ToolError(error=f"no run {run_id!r} under {runs}")
        files: dict[str, object] = {}
        for file in sorted(match.iterdir()):
            # A run folder is checkout content on a hosted server. The jail is
            # on resolved paths, so a symlink here must not read out of it.
            if file.is_symlink():
                continue
            if file.suffix == ".json":
                try:
                    files[file.name] = json.loads(file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    files[file.name] = "<unreadable>"
            elif file.is_file() and file.stat().st_size < 64_000:
                files[file.name] = file.read_text(encoding="utf-8", errors="replace")
        metrics.observe_call("get_run", "ok")
        return RunResult(run_id=match.name, files=files)

    @tool(READ_ONLY)
    def doctor() -> DoctorResult:
        """CHEAP (seconds): can this server scan, and can it verify? Checks the
        interpreter, the scanner imports, Docker, and the project's config."""
        checks: list[dict] = []
        checks.append(
            {"check": "python", "ok": sys.version_info >= (3, 11), "detail": sys.version.split()[0]}
        )
        try:
            import libcst  # noqa: F401

            checks.append({"check": "scanner", "ok": True, "detail": "libcst importable"})
        except ImportError as exc:
            checks.append({"check": "scanner", "ok": False, "detail": str(exc)})
        if settings.verify_enabled and docker_needed():
            checks.append(
                {"check": "docker", "ok": docker_reachable(), "detail": "needed by verify_handler"}
            )
        checks.append(
            {
                "check": "project root",
                "ok": runtime.sandbox.root.is_dir(),
                "detail": str(runtime.sandbox.root),
            }
        )
        config = runtime.sandbox.find_config()
        checks.append(
            {
                "check": "raceguard.yaml",
                "ok": config is not None,
                "detail": str(config) if config else "not found",
            }
        )
        metrics.observe_call("doctor", "ok")
        return DoctorResult(
            checks=checks,
            ok=all(c["ok"] for c in checks),
            project_root=str(runtime.sandbox.root),
            verify_enabled=settings.verify_enabled,
        )

    # -- expensive -----------------------------------------------------

    @mcp.tool(annotations=VERIFY)
    def verify_handler(
        target_id: str,
        trials: int = settings.default_trials,
        config_path: str | None = None,
    ) -> VerifyResult:
        """EXPENSIVE (about 15 seconds, needs Docker): boots an ephemeral
        PostgreSQL and fires concurrent requests at one target.

        Call this only for a target already flagged by analyze_handler. It is
        capped per client session and per target per hour, and only a bounded
        number run at once server-wide; exceeding either returns a structured
        explanation with a retry hint rather than queueing. Defaults to
        inprocess mode so the loop stays responsive; inprocess cannot reproduce
        races that need more than one process, and the verdict says so.
        """
        refused = _admit("verify_handler", target_id)
        if refused:
            return VerifyResult(error=refused[0], summary=refused[1], retry_after_s=refused[2])
        client = current_client.get()

        resolved = _sandboxed(config_path) if config_path else None
        if isinstance(resolved, ToolError):
            metrics.observe_call("verify_handler", "refused")
            return VerifyResult(error=resolved.error, summary="refused: sandbox")
        try:
            config_file = resolved or runtime.sandbox.find_config()
            if config_file is None:
                metrics.observe_call("verify_handler", "error")
                return VerifyResult(
                    error=f"no raceguard.yaml inside {runtime.sandbox.root}",
                    summary="refused: configuration",
                )
            config = load_config(str(config_file))
        except RaceGuardError as exc:
            metrics.observe_call("verify_handler", "error")
            return VerifyResult(error=exc.render(), summary="refused: configuration")
        try:
            target = config.target(target_id)
        except RaceGuardError as exc:
            metrics.observe_call("verify_handler", "error")
            return VerifyResult(error=exc.render(), summary="refused: unknown target")

        if not budget.acquire():
            metrics.observe_call("verify_handler", "busy")
            return VerifyResult(
                error=(
                    f"{budget.in_flight} verification(s) already running and the server "
                    f"allows {settings.max_concurrent_verifies} at once; try again shortly"
                ),
                summary="refused: busy",
                retry_after_s=20,
            )

        from ..harness import start_run, verify_target
        from ..synth import derive_for_target

        config.defaults.mode = "inprocess"
        trials = max(1, min(trials, 50))
        budget.record(client, target_id)
        started = time.monotonic()
        context = None
        try:
            context = start_run(config)
            invariant = derive_for_target(
                config, target, admin_url=context.admin_url, template=config.database.template_name
            )
            verdict: Verdict = asyncio.run(
                verify_target(context, target, invariant, trials=trials, amplify=True)
            )
        except RaceGuardError as exc:
            metrics.observe_call("verify_handler", "aborted")
            return VerifyResult(error=exc.render(), summary="aborted")
        except Exception as exc:  # noqa: BLE001 - never leak a traceback over the wire
            log.exception("verify_handler failed for %s", target_id)
            metrics.observe_call("verify_handler", "error")
            return VerifyResult(error=f"verification failed: {exc!r}", summary="aborted")
        finally:
            if context is not None:
                context.cleanup()
            budget.release()
            metrics.observe_verify(time.monotonic() - started)

        metrics.observe_call("verify_handler", "violated" if verdict.violated else "clean")
        # A warning note means the run probably measured the wrong thing (an
        # ORM attribute decrement makes both requests write the same value, so
        # a non_negative check never trips while the resource is oversold).
        # Buried in verdict.notes it is invisible: an agent reads `summary`,
        # sees a clean "not reproduced", and concludes there is no race. That
        # is the exact false negative this tool exists to prevent, so the
        # warning is promoted to the summary and to its own field.
        warnings = [n for n in verdict.notes if n.startswith("WARNING")]
        summary = verdict.summary()
        if warnings:
            summary = (
                f"{summary} -- {len(warnings)} WARNING(S): read `warnings` before trusting this"
            )
        return VerifyResult(
            verdict=verdict.model_dump(mode="json"),
            summary=summary,
            warnings=warnings,
        )

    @tool(VERIFY)
    def verify_finding(
        finding_id: str,
        path: str = ".",
        target_id: str | None = None,
        delay_ms: int = 50,
        runs: int = 3,
        concurrency: int = 15,
    ) -> LiveResult:
        """EXPENSIVE (seconds per run; runs the app): confirms one finding live.

        Copies the project into a temporary sandbox, inserts a `delay_ms` sleep
        right before the write the scanner located (0 turns widening off),
        boots app.module with uvicorn on a free port against the app's own
        database, then `runs` times: app.reset, `concurrency` simultaneous
        requests, invariant check. Returns CONFIRMED, FALSE_POSITIVE or
        INCONCLUSIVE, and for CONFIRMED the proof: lines, snippets, HTTP status
        breakdown, expected against actual state, and ranked remediations.
        A CONFIRMED run also times the unpatched code for verify_patch to
        compare with, so call this before editing. The project tree is never
        written to.
        """
        from ..harness.gates import measure
        from ..harness.sandbox import proof, verify_live
        from ..patch import advise

        refused = _admit("verify_finding", finding_id)
        if refused:
            return LiveResult(error=refused[0], summary=refused[1], retry_after_s=refused[2])
        inputs = _live_inputs(path, finding_id, target_id)
        if isinstance(inputs, ToolError):
            metrics.observe_call("verify_finding", "error")
            return LiveResult(error=inputs.error + (f" ({inputs.hint})" if inputs.hint else ""))
        config, target, finding, sql, scanned = inputs
        if finding is None:
            return LiveResult(
                error=f"no finding {finding_id!r} in a fresh scan; run analyze_handler"
            )
        if not budget.acquire():
            return LiveResult(error="another verification is running", retry_after_s=20)
        budget.record(current_client.get(), finding_id)
        evidence = sample = None
        concurrency = max(2, min(concurrency, 64))
        try:
            verdict = verify_live(
                config,
                target,
                finding,
                sql,
                delay_ms=max(0, delay_ms),
                runs=max(1, min(runs, 20)),
                concurrency=concurrency,
            )
            if verdict.classification == "CONFIRMED":
                evidence = proof(finding, verdict, advise(finding, sql))
                try:
                    sample = measure(config, target, concurrency=concurrency)
                    runtime.remember(str(config.root), target.id, sample)
                except RaceGuardError as exc:
                    verdict.notes.append(f"could not time the unpatched code: {exc.message}")
        finally:
            budget.release()
        metrics.observe_call("verify_finding", verdict.classification or "error")
        return LiveResult(
            classification=verdict.classification,
            summary=f"{verdict.classification}: {verdict.notes[0]}",
            proof=evidence,
            perf=sample,
            verdict=verdict.model_dump(mode="json"),
            timings=_timings(scanned, [verdict]),
        )

    @tool(VERIFY)
    def verify_patch(
        target_id: str | None = None,
        finding_id: str | None = None,
        path: str = ".",
        delay_ms: int = 50,
        runs: int = 3,
        concurrency: int = 15,
    ) -> PatchResult:
        """EXPENSIVE (about 10 seconds): the closed loop after a code change.

        RESOLVED needs three gates, each reported in `check.gates`:
        1. static: a rescan finds no race and recognises a guard on the route;
        2. invariant: `runs` bursts hold at delay 0 and again at `delay_ms`,
           placed in the window that is left or inside the new guard;
        3. quality: valid requests still succeed, and unrelated requests do not
           queue. `check.perf` has req/s, p50 and p95 before and after.
        Otherwise STILL_VULNERABLE, FUNCTIONAL_REGRESSION (valid requests are
        rejected), RESOLVED_WITH_PERF_WARNING (correct, but too coarse a lock)
        or INCONCLUSIVE. Pass the target id, or the finding id from before the
        change; run verify_finding before editing so there is a "before".
        """
        from ..harness.gates import verify_patch as check_patch

        key = target_id or finding_id or ""
        refused = _admit("verify_patch", key)
        if refused:
            return PatchResult(error=refused[0], detail=refused[1], retry_after_s=refused[2])
        inputs = _live_inputs(path, finding_id, target_id)
        if isinstance(inputs, ToolError):
            metrics.observe_call("verify_patch", "error")
            return PatchResult(error=inputs.error + (f" ({inputs.hint})" if inputs.hint else ""))
        config, target, _, sql, result = inputs
        if not budget.acquire():
            return PatchResult(error="another verification is running", retry_after_s=20)
        budget.record(current_client.get(), key)
        try:
            check = check_patch(
                config,
                target,
                [f for f in result.findings if target.serves(f.route)],
                [f for f in result.guarded if target.serves(f.route)],
                sql,
                before=runtime.baselines.get((str(config.root), target.id)),
                delay_ms=max(0, delay_ms),
                runs=max(1, min(runs, 20)),
                concurrency=max(2, min(concurrency, 64)),
            )
        finally:
            budget.release()
        metrics.observe_call("verify_patch", check.status)
        return PatchResult(
            status=check.status,
            detail=check.detail,
            check=check.model_dump(mode="json"),
            timings=_timings(result, check.verdicts),
        )

    @tool(VERIFY)
    def export_findings(
        path: str = ".",
        out: str = ".raceguard/mcp_findings.json",
        verify: bool = False,
        runs: int = 3,
    ) -> ExportResult:
        """CHEAP without verify, EXPENSIVE with it: writes every finding as
        benchmark predictions ({"tool", "findings": [{file_path, function_name,
        line_start, line_end, bug_class, confidence, confirmed}]}), the format a
        precision / recall / F1 evaluator scores against a ground_truth.json.
        With verify=True each finding that has a target is run live and
        `confirmed` is true only when it came back CONFIRMED. Writes only `out`.
        """
        from ..harness.sandbox import verify_live
        from ..synth import from_config

        resolved = _sandboxed(path)
        if isinstance(resolved, ToolError):
            return ExportResult(error=resolved.error)
        root = runtime.sandbox.anchor(resolved)
        destination = _sandboxed(str(root / out))
        if isinstance(destination, ToolError):
            return ExportResult(error=destination.error)
        result = _scan(root)
        confirmed: dict[str, bool] = {}
        if verify:
            refused = _admit("export_findings", "export")
            if refused:
                return ExportResult(error=refused[0])
            config_path = runtime.sandbox.find_config(root)
            if config_path is None:
                return ExportResult(error=f"verify=True needs a raceguard.yaml under {root}")
            try:
                config = load_config(str(config_path))
            except RaceGuardError as exc:
                return ExportResult(error=exc.render())
            if runtime.sandbox.uploaded:
                config.app.python = None
            if not budget.acquire():
                return ExportResult(error="another verification is running")
            budget.record(current_client.get(), "export")
            try:
                for finding in result.findings:
                    target = next(
                        (t for t in config.targets if t.finding_id == finding.id), None
                    ) or next(
                        (t for t in config.targets if t.route and t.serves(finding.route)), None
                    )
                    if target is None:
                        continue
                    verdict = verify_live(
                        config, target, finding, from_config(target), runs=max(1, min(runs, 20))
                    )
                    confirmed[finding.id] = verdict.classification == "CONFIRMED"
            finally:
                budget.release()
        predictions = {
            "tool": "raceguard-mcp",
            "findings": [_prediction(f, confirmed.get(f.id, False)) for f in result.findings],
            "guarded": [_prediction(f, False) for f in result.guarded],
        }
        if not runtime.sandbox.uploaded:
            write_predictions(destination, predictions)
        metrics.observe_call("export_findings", "ok")
        return ExportResult(
            path="" if runtime.sandbox.uploaded else str(destination),
            count=len(result.findings),
            confirmed=sum(confirmed.values()),
            predictions=predictions,
        )


def _timings(scanned: ScanResult, verdicts: list[Verdict]) -> Timings:
    return Timings(
        static_ms=round(scanned.duration_s * 1000, 1),
        sandbox_boot_ms=sum(v.timings.sandbox_boot_ms or 0 for v in verdicts),
        dynamic_ms=sum(v.timings.dynamic_ms or 0 for v in verdicts),
    )


def _prediction(finding: Finding, confirmed: bool) -> dict:
    sites = [s for s in (finding.read_site, finding.decision_site, finding.write_site) if s]
    view = CandidateFinding.of(finding)
    return {
        **view.model_dump(mode="json"),
        "line_start": min(s.start_line for s in sites),
        "line_end": max(s.end_line for s in sites),
        "confirmed": confirmed,
    }


def docker_needed() -> bool:
    """verify_handler runs in process, so Docker only ever supplies its database."""
    return not os.environ.get("RACEGUARD_DATABASE_URL")


def docker_reachable(timeout_s: float = 5.0) -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return (
            subprocess.run(["docker", "info"], capture_output=True, timeout=timeout_s).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


def _writable(directory: Path) -> bool:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / ".probe"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False
