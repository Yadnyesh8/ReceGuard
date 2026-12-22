"""End-to-end benchmark: detect, prove, fix, prove again, for every target.

    .venv/bin/python bench/run.py                    # both apps, needs Docker
    .venv/bin/python bench/run.py --app realworld    # one app
    .venv/bin/python bench/run.py --only gift_redeem # one target

For each target in an example app's raceguard.yaml it copies the app into a
fresh git repository (so no fix can affect another target) and runs the real
CLI, exactly as a user would:

    1. raceguard scan               is there a finding on this target's route?
    2. raceguard verify -t ID       is the race real? (VIOLATED = proven)
    3. raceguard fix -t ID --apply  patch, reverify, run the app's tests;
                                    kept only if both pass
    4. raceguard verify -t ID       the same harness again on the patched copy

It also scans the correctly written endpoints to count false positives.
Results go to bench/results.json and bench/RESULTS.md. Nothing is mocked: a
target that fails a step is recorded as failing that step.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from raceguard import __version__  # noqa: E402
from raceguard.config import load_config  # noqa: E402

BIN = Path(sys.executable).parent
OUT = Path(__file__).resolve().parent

# What a reader would call each bug, decided from the source report before the
# scanner ran. A finding with a different pattern still counts as detected;
# the label match is reported separately.
APPS: dict[str, dict] = {
    "shop": {
        "held_out": False,
        "expected": {
            "purchase": "oversell",
            "transfer": "lost_update",
            "coupon_redeem": "single_use",
            "signup": "duplicate_insert",
            "team_join": "aggregate_limit",
        },
        "correct_routes": ["POST /products/{product_id}/purchase"],
    },
    "realworld": {
        "held_out": True,
        "expected": {
            "card_transfer": "lost_update",
            "offer_accept": "single_use",
            "gift_redeem": "single_use",
            "register": "duplicate_insert",
            "invite_limit": "oversell",
            "staff_limit": "aggregate_limit",
            "promo_once": "duplicate_insert",
            "vote_once": "duplicate_insert",
            "email_reward": "single_use",
        },
        "correct_routes": [
            "POST /cards/transfer-locked",
            "POST /offers/{offer_id}/accept-once",
            "POST /handles",
        ],
    },
}


@dataclass
class Case:
    app: str
    target: str
    expected: str
    detected: bool = False
    patterns: list[str] = field(default_factory=list)
    label_match: bool = False
    proven: bool = False
    before: str = ""
    applied: bool = False
    strategy: str | None = None
    failed_step: str | None = None
    holds_after: bool = False
    after: str = ""
    seconds: float = 0.0
    note: str = ""


def env(workspace: Path) -> dict[str, str]:
    return {
        **os.environ,
        "PATH": f"{BIN}{os.pathsep}{os.environ['PATH']}",
        # the app's tests inside `fix --apply` must import this copy, not the
        # editable install that points at examples/
        "PYTHONPATH": str(workspace),
        "PYTHONDONTWRITEBYTECODE": "1",
        "NO_COLOR": "1",
    }


def raceguard(workspace: Path, *args: str, timeout: int = 1800) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(BIN / "raceguard"), *args],
        cwd=workspace,
        env=env(workspace),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def latest_run(workspace: Path, name: str):
    runs = sorted(
        (workspace / ".raceguard" / "runs").glob(f"*/{name}"), key=lambda p: p.stat().st_mtime
    )
    return json.loads(runs[-1].read_text()) if runs else None


def workspace_for(app: str) -> Path:
    path = Path(tempfile.mkdtemp(prefix=f"raceguard-bench-{app}-"))
    shutil.rmtree(path)
    shutil.copytree(
        REPO / "examples" / app,
        path,
        ignore=shutil.ignore_patterns(".raceguard", "__pycache__", "*.egg-info", ".pytest_cache"),
    )
    ignored = ("__pycache__/", "*.pyc", ".raceguard/", ".pytest_cache/", "*.egg-info/")
    (path / ".gitignore").write_text("\n".join(ignored) + "\n")
    git = ("git", "-c", "user.name=bench", "-c", "user.email=bench@example.com")
    for command in (("init", "-q"), ("add", "-A"), ("commit", "-qm", "before")):
        subprocess.run([*git, *command], cwd=path, check=True, capture_output=True)
    return path


def scan(workspace: Path) -> list[dict]:
    result = raceguard(workspace, "scan", ".", "--format", "json", "--fail-on", "never")
    return json.loads(result.stdout)["scan"]["findings"]


def describe(verdicts) -> tuple[bool, str]:
    if not verdicts:
        return False, "no verdict recorded"
    amplified = verdicts[0]
    text = f"{amplified['violating_trials']}/{amplified['usable_trials']} trials violated"
    return bool(amplified["violated"]), text


def run_case(app: str, target, expected: str) -> Case:
    case = Case(app=app, target=target.id, expected=expected)
    started = time.monotonic()
    workspace = workspace_for(app)
    try:
        hits = [f for f in scan(workspace) if target.serves(f["route"])]
        case.detected = bool(hits)
        case.patterns = sorted({f["pattern"] for f in hits})
        case.label_match = expected in case.patterns

        raceguard(workspace, "verify", "-t", target.id)
        case.proven, case.before = describe(latest_run(workspace, "verdicts.json"))
        if not case.proven:
            case.note = "the race did not reproduce before the fix, so there is nothing to prove"
            return case

        fixed = raceguard(workspace, "fix", "-t", target.id, "--apply")
        patches = latest_run(workspace, "patches.json") or []
        case.strategy = patches[0]["strategy"] if patches else None
        case.applied = fixed.returncode == 0 and bool(patches) and patches[0].get("applied")
        if not case.applied:
            output = fixed.stdout + fixed.stderr
            marker = "step '"
            if marker in output:
                case.failed_step = output.split(marker, 1)[1].split("'", 1)[0]
            elif "nothing to fix" in output:
                case.failed_step = "no finding to patch"
            else:
                case.failed_step = "fix"
            return case

        raceguard(workspace, "verify", "-t", target.id)
        violated, case.after = describe(latest_run(workspace, "verdicts.json"))
        case.holds_after = not violated
        return case
    except Exception as exc:  # noqa: BLE001 - a crash is a result, recorded as such
        case.note = f"benchmark error: {exc!r}"
        return case
    finally:
        case.seconds = round(time.monotonic() - started, 1)
        shutil.rmtree(workspace, ignore_errors=True)


def false_positives(app: str, routes: list[str]) -> list[str]:
    from raceguard.config import Target

    workspace = workspace_for(app)
    try:
        findings = scan(workspace)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
    flagged = []
    for route in routes:
        probe = Target(id="probe", route=route)
        if any(probe.serves(f["route"]) for f in findings):
            flagged.append(route)
    return flagged


def rate(part: int, whole: int) -> str:
    return f"{part}/{whole} ({100 * part / whole:.0f}%)" if whole else "0/0"


def summarise(cases: list[Case], fps: dict[str, list[str]], correct: dict[str, int]) -> dict:
    groups: dict[str, list[Case]] = {"all": cases}
    for app in {c.app for c in cases}:
        groups[app] = [c for c in cases if c.app == app]
    summary = {}
    for name, group in groups.items():
        total = len(group)
        apps = [name] if name != "all" else sorted({c.app for c in group})
        safe = sum(correct.get(a, 0) for a in apps)
        flagged = sum(len(fps.get(a, [])) for a in apps)
        summary[name] = {
            "targets": total,
            "detected": sum(c.detected for c in group),
            "label_match": sum(c.label_match for c in group),
            "proven": sum(c.proven for c in group),
            "applied": sum(c.applied for c in group),
            "holds_after": sum(c.holds_after for c in group),
            "correct_endpoints": safe,
            "false_positives": flagged,
        }
    return summary


def markdown(cases: list[Case], summary: dict, fps: dict, meta: dict) -> str:
    lines = [
        "# End-to-end benchmark results",
        "",
        f"RaceGuard {meta['version']}, {meta['date']}, {meta['platform']}. "
        f"Generated by `bench/run.py`; do not edit by hand.",
        "",
        "Each target ran in its own fresh copy of the app: scan, `verify`, "
        "`fix --apply` (patch, reverify, run the app's tests, keep only if both "
        "pass), then `verify` again on the patched copy.",
        "",
        "| Set | Detected | Label matched | Race proven | Fix applied | Race gone after | "
        "False positives |",
        "|---|---|---|---|---|---|---|",
    ]
    names = {"shop": "shop (development set)", "realworld": "realworld (held out)", "all": "all"}
    for name in [n for n in ("shop", "realworld", "all") if n in summary]:
        s = summary[name]
        t = s["targets"]
        lines.append(
            f"| {names[name]} | {rate(s['detected'], t)} | {rate(s['label_match'], t)} | "
            f"{rate(s['proven'], t)} | {rate(s['applied'], t)} | {rate(s['holds_after'], t)} | "
            f"{s['false_positives']} of {s['correct_endpoints']} correct endpoints |"
        )
    lines += [
        "",
        '"Race gone after" is the end-to-end fix rate: proven before, patched, '
        "tests passing, and not reproduced by the same harness afterwards. That "
        "is evidence bounded by the trial count, the seed and the concurrency; "
        "it is not a proof that the code is correct.",
        "",
        "| App | Target | Expected | Scanner said | Before | Strategy | After | Time |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for c in cases:
        said = ", ".join(c.patterns) if c.patterns else "not detected"
        if c.applied:
            after = c.after
        elif c.proven:
            after = f"not applied ({c.failed_step})"
        else:
            after = "n/a"
        lines.append(
            f"| {c.app} | `{c.target}` | {c.expected} | {said} | {c.before or 'n/a'} | "
            f"{c.strategy or 'n/a'} | {after} | {c.seconds:.0f}s |"
        )
    notes = [c for c in cases if c.note]
    if notes or any(fps.values()):
        lines += ["", "Notes:", ""]
        for c in notes:
            lines.append(f"- `{c.target}`: {c.note}")
        for app, routes in fps.items():
            for route in routes:
                lines.append(f"- {app}: the correctly written `{route}` was flagged")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--app", choices=sorted(APPS), action="append")
    parser.add_argument("--only", action="append", help="target id; repeatable")
    args = parser.parse_args()

    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        raise SystemExit("Docker is not running. Start Docker Desktop and try again.")

    apps = args.app or list(APPS)
    cases: list[Case] = []
    fps: dict[str, list[str]] = {}
    correct: dict[str, int] = {}
    for app in apps:
        spec = APPS[app]
        fps[app] = false_positives(app, spec["correct_routes"])
        correct[app] = len(spec["correct_routes"])
        config = load_config(str(REPO / "examples" / app / "raceguard.yaml"))
        for target in config.targets:
            if args.only and target.id not in args.only:
                continue
            print(f"[{app}] {target.id} ...", flush=True)
            case = run_case(app, target, spec["expected"].get(target.id, "?"))
            print(
                f"    detected={case.detected} proven={case.proven} applied={case.applied} "
                f"holds_after={case.holds_after} strategy={case.strategy} "
                f"step={case.failed_step} {case.seconds}s {case.note}",
                flush=True,
            )
            cases.append(case)

    summary = summarise(cases, fps, correct)
    meta = {
        "version": __version__,
        "date": date.today().isoformat(),
        "platform": f"{platform.system()} {platform.machine()}, Python {platform.python_version()}",
    }
    payload = {
        "meta": meta,
        "summary": summary,
        "false_positives": fps,
        "cases": [asdict(c) for c in cases],
    }
    if args.only:
        print(json.dumps(summary, indent=2))
        return
    (OUT / "results.json").write_text(json.dumps(payload, indent=2) + "\n")
    (OUT / "RESULTS.md").write_text(markdown(cases, summary, fps, meta))
    print((OUT / "RESULTS.md").read_text())


if __name__ == "__main__":
    main()
