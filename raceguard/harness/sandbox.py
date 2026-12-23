"""Live verification: the project's app, run from a throwaway copy, against its own database.

Where the container harness owns a disposable PostgreSQL, this mode drives
the app the way a developer runs it: ``uvicorn`` on a free port, the app's own
``DATABASE_URL``, and a reset hook (``POST /admin/reset`` or a shell command)
before every trial. The target repository is never written to: the code is
copied into a temporary directory first, and the race-widening delay is
inserted there, at the AST level, immediately before the write the scanner
located. A source-level delay reaches windows the SQLAlchemy cursor shim
cannot: process memory, the file system, and helpers with no SQL at all.

Classification is deterministic: one violating trial is CONFIRMED; a burst
that never reached a 2xx, a 422, or an app that would not start is
INCONCLUSIVE; anything else held with the window widened and is
FALSE_POSITIVE for this seed and concurrency.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import socket
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import libcst as cst
from libcst.metadata import MetadataWrapper, PositionProvider

from .. import db
from ..config import Config, Target
from ..contracts import (
    GUARD_NO_AWAIT,
    CandidateFinding,
    Classification,
    Finding,
    Invariant,
    Proof,
    StrategyOption,
    Timings,
    TrialRecord,
    Verdict,
)
from ..errors import InfrastructureError, TargetConfigError
from .fire import Request, fire
from .stats import summarise

DEFAULT_DELAY_MS = 50
DEFAULT_CONCURRENCY = 15
DEFAULT_RUNS = 3
_IGNORE = shutil.ignore_patterns(
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".raceguard"
)


# --------------------------------------------------------------------------
# Sandbox and AST delay injection
# --------------------------------------------------------------------------


@contextmanager
def sandbox_copy(root: Path) -> Iterator[Path]:
    root = root.resolve()
    with tempfile.TemporaryDirectory(prefix="raceguard-sandbox-") as tmp:
        copy = Path(tmp) / (root.name or "project")
        shutil.copytree(root, copy, ignore=_IGNORE, symlinks=True)
        yield copy


class _InsertDelay(cst.CSTTransformer):
    METADATA_DEPENDENCIES = (PositionProvider,)

    def __init__(self, function: str, line: int, delay_ms: int, blocking: bool) -> None:
        self.blocking = blocking
        self.function, self.line, self.seconds = function, line, delay_ms / 1000
        self.stack: list[cst.FunctionDef] = []
        self.done = False

    def visit_FunctionDef(self, node: cst.FunctionDef) -> None:
        self.stack.append(node)

    def leave_FunctionDef(self, original, updated):
        self.stack.pop()
        return updated

    def leave_IndentedBlock(self, original, updated):
        if self.done or not any(f.name.value == self.function for f in self.stack):
            return updated
        body = list(updated.body)
        # Blocks are left innermost first, so the first statement found to
        # contain the line is the smallest one that does.
        for i, stmt in enumerate(original.body):
            if self._covers(stmt):
                body.insert(i, cst.SimpleStatementLine([self._sleep()]))
                self.done = True
                return updated.with_changes(body=body)
        return updated

    def leave_SimpleStatementSuite(self, original, updated):
        """``if free: claim()`` has no line of its own to insert before."""
        if self.done or not any(f.name.value == self.function for f in self.stack):
            return updated
        if not self._covers(original):
            return updated
        self.done = True
        return updated.with_changes(body=[self._sleep(), *updated.body])

    def _covers(self, node: cst.CSTNode) -> bool:
        pos = self.get_metadata(PositionProvider, node)
        return pos.start.line <= self.line <= pos.end.line

    def _sleep(self) -> cst.Expr:
        call = f'__import__("time").sleep({self.seconds})'
        if self.stack[-1].asynchronous is not None and not self.blocking:
            call = f'await __import__("asyncio").sleep({self.seconds})'
        return cst.Expr(cst.parse_expression(call))


def inject_delay(
    path: Path, function: str, use_line: int, delay_ms: int, *, blocking: bool = False
) -> bool:
    """Sleep ``delay_ms`` right before the statement ``use_line`` belongs to,
    inside ``function``. Returns False when there is none. Only ever called on
    a sandbox copy. ``blocking`` holds the event loop instead of awaiting."""
    if delay_ms <= 0:
        return False
    module = cst.parse_module(path.read_text(encoding="utf-8"))
    transformer = _InsertDelay(function, use_line, delay_ms, blocking)
    new = MetadataWrapper(module).visit(transformer)
    if transformer.done:
        path.write_text(new.code, encoding="utf-8")
    return transformer.done


def windows_of(finding: Finding) -> list[tuple[str, str, int]]:
    """(file, function, line) of every place a delay lands inside the gap, best first.

    Best is the write itself, wherever the call chain put it. A synchronous
    helper under an async route is the exception: ``time.sleep`` there stops the
    event loop, so the other requests wait too and the window never opens. The
    route's own call is used instead, as long as the read is on an earlier line.
    """
    handler = finding.handler.rsplit(":", 1)[-1].rsplit(".", 1)[-1]
    read, write, use = finding.read_site, finding.write_site, finding.use_at
    call = [(write.file, handler, write.start_line)] if read.end_line < write.start_line else []
    if use is None:
        return call or [(write.file, handler, write.start_line)]
    actual = (use.file, use.function, use.start_line)
    if finding.is_async and not use.is_async:
        return [*call, actual]
    return [actual, *call]


def widen(finding: Finding, app_root: Path, delay_ms: int) -> tuple[str, str, int] | None:
    """Insert the delay in the sandbox copy; where it went, or None.

    Code that is safe because it never awaits would be broken by an ``await``
    put in the middle of it, so there the delay is one that lets nobody in.
    """
    blocking = finding.guard_found == GUARD_NO_AWAIT
    for file, function, line in windows_of(finding):
        path = (app_root / file).resolve()
        # A symlink in the project still points at the original file.
        if path.is_relative_to(app_root.resolve()) and path.is_file():
            if inject_delay(path, function, line, delay_ms, blocking=blocking):
                return file, function, line
    return None


# --------------------------------------------------------------------------
# The app
# --------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def booted(config: Config, app_root: Path, *, timeout_s: float = 30.0) -> Iterator[str]:
    """uvicorn on a free port from ``app_root``, healthy, torn down after."""
    if not config.app.module:
        raise TargetConfigError(
            "live verification needs app.module in raceguard.yaml",
            hint='app.module looks like "shop.main:app"',
        )
    port = _free_port()
    source = app_root / config.app.source_root
    env = {**os.environ, **config.app.env, "PYTHONPATH": str(source)}
    log_path = app_root / ".raceguard-app.log"
    with log_path.open("wb") as log:
        proc = subprocess.Popen(
            [
                config.interpreter,
                "-m",
                "uvicorn",
                config.app.module,
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--app-dir",
                str(source),
            ],
            cwd=source,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + timeout_s
        while True:
            if proc.poll() is not None:
                raise InfrastructureError(
                    f"the app exited with {proc.returncode} before it was healthy:\n"
                    + _tail(log_path)
                )
            try:
                if httpx.get(base + config.app.health_path, timeout=1).status_code < 500:
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                raise InfrastructureError(
                    f"{config.app.health_path} not healthy after {timeout_s:.0f}s:\n"
                    + _tail(log_path)
                )
            time.sleep(0.05)
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def _tail(path: Path, lines: int = 25) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


async def reset(client: httpx.AsyncClient, config: Config, app_root: Path) -> None:
    hook = config.app.reset
    if not hook:
        return
    verb, _, path = hook.partition(" ")
    if hook.startswith("/"):
        verb, path = "POST", hook
    if path.startswith("/") and verb.upper() in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
        response = await client.request(verb.upper(), path)
        if response.status_code >= 400:
            raise InfrastructureError(f"reset hook {hook!r} returned {response.status_code}")
        return
    env = {**os.environ, **config.app.env}
    # `python seed.py` and `alembic` mean the app's, activated or not.
    env["PATH"] = os.pathsep.join([str(Path(config.interpreter).parent), env.get("PATH", "")])
    done = subprocess.run(
        shlex.split(hook), cwd=app_root, env=env, capture_output=True, timeout=120
    )
    if done.returncode != 0:
        raise InfrastructureError(f"reset command {hook!r} failed: {done.stderr.decode()[-800:]}")


def render(payload, i: int):
    """``"{i}"`` becomes the integer i, ``{i}`` inside a string its digits."""
    text = json.dumps(payload).replace('"{i}"', str(i)).replace("{i}", str(i))
    return json.loads(text)


def requests_for(target: Target, n: int) -> list[Request]:
    method, path = target.method_and_path()
    return [
        Request(method=method, path=path, payload=render(target.payload, i), headers=target.headers)
        for i in range(1, n + 1)
    ]


# --------------------------------------------------------------------------
# Invariants
# --------------------------------------------------------------------------


def live_invariant(target: Target, sql: Invariant | None) -> Invariant:
    """The SQL invariant when there is one, else a record of the HTTP checks."""
    if sql is not None:
        return sql
    checks = []
    if target.max_successes is not None:
        checks.append(f"at most {target.max_successes} request(s) succeed")
    if target.success_counter is not None:
        c = target.success_counter
        checks.append(f"{c.path}[{c.key}] equals the number of 2xx")
    if not checks:
        raise TargetConfigError(
            f"target {target.id!r} has nothing to check",
            hint="give it an invariant, max_successes, or success_counter",
        )
    return Invariant(
        kind="single_use" if target.max_successes is not None else "conservation",
        table="",
        predicate="; ".join(checks),
        check_sql="-- checked against the HTTP responses and the running app",
        source="config",
        derivation=f"max_successes / success_counter on target {target.id!r}",
    )


def _db_url(config: Config) -> str | None:
    name = config.app.database_url_env
    return config.app.env.get(name) or os.environ.get(name)


async def _judge(
    client, config: Config, target: Target, sql: Invariant | None, codes: list[int]
) -> tuple[bool, dict]:
    successes = sum(200 <= c < 300 for c in codes)
    broken: list[str] = []
    state: dict = {"successes": successes}
    if target.max_successes is not None and successes > target.max_successes:
        broken.append(f"{successes} requests succeeded, at most {target.max_successes} allowed")
    if target.success_counter is not None:
        c = target.success_counter
        value = (await client.get(c.path)).json().get(c.key)
        state[c.key] = value
        if value != successes:
            broken.append(f"{c.key}={value} after {successes} successful increments")
    if sql is not None:
        url = _db_url(config)
        if not url:
            raise TargetConfigError(
                f"target {target.id!r} has a SQL invariant but ${config.app.database_url_env} "
                f"is not set",
                hint="set it in the environment or under app.env",
            )
        violated, rows = await asyncio.to_thread(db.check_invariant, url, sql.check_sql, sql.params)
        state["violating_rows"] = rows[:10]
        if violated:
            broken.append(f"{sql.predicate}: {len(rows)} violating row(s)")
    state["violations"] = broken
    return bool(broken), state


# --------------------------------------------------------------------------
# Trials
# --------------------------------------------------------------------------


async def _trial(config, target, sql, base, app_root, *, index, concurrency) -> TrialRecord:
    """Reset, one burst, and the invariant read back from the real state."""
    limits = httpx.Limits(
        max_connections=concurrency + 10, max_keepalive_connections=concurrency + 10
    )
    url = _db_url(config)
    postgres = url if url and url.startswith("postgres") else None
    record = TrialRecord(index=index, concurrency=concurrency)
    async with httpx.AsyncClient(base_url=base, limits=limits, timeout=30) as client:
        await asyncio.gather(*(client.get(config.app.health_path) for _ in range(concurrency)))
        started = time.perf_counter()
        try:
            await reset(client, config, app_root)
            before = await asyncio.to_thread(db.table_rows, postgres) if postgres else {}
            result = await fire(
                target.sync or config.defaults.sync,
                requests_for(target, concurrency),
                client=client,
                base_url=base,
                health_path=config.app.health_path,
                timeout_s=config.defaults.trial_timeout_s,
            )
            record.status_codes = result.status_codes
            record.arrival_spread_ms = round(result.arrival_spread_ms, 3)
            if result.errors and not result.status_codes:
                record.error = "; ".join(result.errors[:3])
            else:
                record.violated, record.final_state = await _judge(
                    client, config, target, sql, result.status_codes
                )
                record.final_state["bodies"] = result.bodies[:3]
                if postgres:
                    after = await asyncio.to_thread(db.table_rows, postgres)
                    record.state_diff = db.state_diff(before, after)
        except (InfrastructureError, TargetConfigError):
            raise
        except Exception as exc:  # noqa: BLE001 - one bad trial must not kill the run
            record.error = repr(exc)
        record.duration_s = round(time.perf_counter() - started, 3)
    return record


def classify(records: list[TrialRecord], *, widened: bool) -> tuple[Classification, str]:
    if any(r.violated for r in records):
        hit = sum(r.violated for r in records)
        return "CONFIRMED", f"invariant broken in {hit} of {len(records)} trials"
    codes = Counter(c for r in records for c in r.status_codes)
    if not codes:
        errors = [r.error for r in records if r.error]
        return "INCONCLUSIVE", "no response received: " + "; ".join(errors[:2])
    if codes.get(422):
        return (
            "INCONCLUSIVE",
            f"{codes[422]} request(s) were rejected with 422: the payload is wrong",
        )
    if not any(200 <= c < 300 for c in codes):
        return "INCONCLUSIVE", (
            f"no request returned 2xx ({dict(codes)}), so the guarded write never ran"
        )
    if not widened:
        return "FALSE_POSITIVE", "invariant held in every trial on natural timing (no delay)"
    return "FALSE_POSITIVE", "invariant held in every trial with the window widened"


def verify_live(
    config: Config,
    target: Target,
    finding: Finding | None,
    sql: Invariant | None,
    *,
    delay_ms: int = DEFAULT_DELAY_MS,
    runs: int = DEFAULT_RUNS,
    concurrency: int | None = None,
) -> Verdict:
    """``runs`` trials, each in its own copy, widened, booted, reset and hit once.

    A fresh copy and process per trial means files and memory start clean without
    the reset hook having to know about them. ``config.root`` is never written to.
    """
    concurrency = concurrency or target.concurrency or DEFAULT_CONCURRENCY
    invariant = live_invariant(target, sql)
    started = time.perf_counter()
    notes: list[str] = []
    widened = False
    records: list[TrialRecord] = []
    failure = None
    try:
        for index in range(runs):
            booting = time.perf_counter()
            with sandbox_copy(config.root) as app_root:
                if finding is not None and delay_ms > 0:
                    place = widen(finding, app_root, delay_ms)
                    widened = place is not None
                    file, function, line = place or windows_of(finding)[0]
                    notes = [
                        f"widened: {delay_ms}ms sleep inserted before {file}:{line} in "
                        f"{function}() in the sandbox copy"
                        if widened
                        else f"WARNING: no statement at {file}:{line} in {function}() to widen; "
                        f"ran on natural timing"
                    ]
                with booted(config, app_root) as base:
                    boot_ms = round((time.perf_counter() - booting) * 1000, 1)
                    record = asyncio.run(
                        _trial(
                            config, target, sql, base, app_root,
                            index=index, concurrency=concurrency,
                        )
                    )  # fmt: skip
                    record.sandbox_boot_ms = boot_ms
                    records.append(record)
    except (InfrastructureError, TargetConfigError) as exc:
        failure = exc.render()
    classification, why = classify(records, widened=widened)
    if failure and classification != "CONFIRMED":
        classification, why = "INCONCLUSIVE", failure
    elif failure:  # a violation already seen stays proven
        notes.append(f"stopped after {len(records)} trial(s): {failure}")
    stats = summarise(records)
    notes = [why, *notes, *stats.notes]
    return Verdict(
        finding_id=finding.id if finding else (target.finding_id or ""),
        target_id=target.id,
        invariant=invariant,
        violated=stats.violated,
        violating_trials=stats.violating,
        total_trials=stats.total,
        usable_trials=stats.usable,
        reproduction_rate=stats.reproduction_rate,
        ci95=stats.ci95,
        amplified=widened,
        amplify_ms=delay_ms if widened else 0,
        sync=target.sync or config.defaults.sync,
        concurrency=concurrency,
        mode="live",
        duration_s=round(time.perf_counter() - started, 3),
        trials=records,
        notes=notes,
        classification=classification,
        timings=Timings(
            sandbox_boot_ms=round(sum(r.sandbox_boot_ms for r in records), 1),
            dynamic_ms=round(sum(r.duration_s for r in records) * 1000, 1),
        ),
    )


def proof(finding: Finding, verdict: Verdict, remediations: list[StrategyOption]) -> Proof:
    statuses = Counter(str(c) for r in verdict.trials for c in r.status_codes)
    broken = next((r for r in verdict.trials if r.violated), TrialRecord(index=0, concurrency=0))
    where = CandidateFinding.of(finding)
    check = finding.check_at or finding.read_site
    guard = finding.guard_at or finding.decision_site
    use = finding.use_at or finding.write_site
    return Proof(
        finding=where,
        check_line=where.check_line,
        guard_line=where.guard_line,
        use_line=where.use_line,
        call_chain=where.call_chain,
        check_snippet=check.snippet,
        guard_snippet=guard.snippet if guard else None,
        use_snippet=use.snippet,
        http_status_counts=dict(sorted(statuses.items())),
        violated_invariant="; ".join(broken.final_state.get("violations", [])),
        expected_state=verdict.invariant.predicate,
        actual_state=broken.final_state,
        state_diff=broken.state_diff,
        remediations=remediations,
    )
