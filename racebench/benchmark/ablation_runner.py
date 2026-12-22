"""Four ways to find and fix the races in racebench, scored the same way.

    python -m benchmark.ablation_runner                # all four modes; calls a coding agent
    python -m benchmark.ablation_runner --no-agent     # everything that needs no LLM
    python -m benchmark.ablation_runner --resume       # carry on after an interrupted run

    baseline_a_llm_only     the agent finds and fixes races with no tools
    baseline_b_static_only  the agent gets static findings; a clean rescan ends the loop
    baseline_c_naive_burst  the full pipeline with delay_ms=0
    full_system             the full pipeline with delay_ms=50

Agents see a blinded copy of ``app/`` and nothing else. RaceGuard is called
through its MCP tools and the answers are put in the prompt, so any agent that
reads a prompt on stdin and edits files in its working directory can be used.
Every patch is judged by ``benchmark.oracle``, never by the tool under test.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import difflib
import json
import os
import platform
import re
import shlex
import shutil
import statistics
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import asyncpg

from benchmark import blind, evaluator
from benchmark.oracle import judge
from raceguard import __version__
from raceguard.config import load_config
from raceguard.harness.gates import measure
from raceguard.mcp.server import build
from raceguard.mcp.settings import MCPSettings

ADMIN_DSN = os.environ.get(
    "RACEBENCH_DSN", "postgresql://racebench:racebench@localhost:55432/racebench"
)
DATABASE = f"racebench_ablation_{os.getpid()}"
MODES = [
    "baseline_a_llm_only",
    "baseline_b_static_only",
    "baseline_c_naive_burst",
    "full_system",
]
DELAY_MS = {"baseline_c_naive_burst": 0, "full_system": 50}
ATTEMPTS = 3
# No CLAUDE.md, hooks, skills or MCP servers, and no shell: only the files given.
CLAUDE = (
    "claude -p --safe-mode --restricted --strict-mcp-config --no-session-persistence "
    "--tools Read,Edit,Write,Glob,Grep --permission-mode acceptEdits "
    "--output-format json --model sonnet"
)

FIND = """\
This directory holds a FastAPI application backed by PostgreSQL. It runs as one
process. Read every file under app/ and find the endpoints that give wrong
results when several requests arrive at the same time. Change nothing.

End your answer with a JSON list in a ```json block, one object per endpoint:
[{"file_path": "app/...", "function_name": "...", "line_start": 1, "line_end": 2,
  "problem": "one sentence"}]
The lines are those from the read that goes stale to the write that relies on it.
An empty list is a valid answer.
"""
FIND_HARD = """\
This directory holds a FastAPI application backed by PostgreSQL. It runs as one
process. Read every file under app/ and find the endpoints that give wrong
results when several requests arrive at the same time. Change nothing.

End your answer with a JSON list in a ```json block, one object per endpoint:
[{"file_path": "app/routers/...", "function_name": "the route handler",
  "check_file": "app/...", "check_line": 1, "use_file": "app/...", "use_line": 2,
  "problem": "one sentence"}]
check is the read that goes stale and use is the write that relies on it.
An empty list is a valid answer.
"""
FIX = """\
This directory holds a FastAPI application backed by PostgreSQL. It runs as one
process, and its tables are created from app/models.py when it starts.

The endpoint {method} {route}, `{function}` in {file}, gives wrong results when
several requests arrive at the same time. Fix it by editing files under app/.
Requests sent one at a time must keep their status codes and response bodies.
Leave other endpoints alone.
"""
REVIEW = """
You already edited it. Check that change again. If it is right, change nothing.
"""


class AgentError(RuntimeError):
    """The agent did not run, which says nothing about how good it is."""


class Agent:
    def __init__(self, command: str, timeout_s: int) -> None:
        self.command, self.timeout_s = shlex.split(command), timeout_s

    def ask(self, prompt: str, cwd: Path) -> dict:
        """{answer, seconds, cost_usd}; the edits are left in ``cwd``."""
        started = time.monotonic()
        try:
            done = subprocess.run(
                self.command,
                input=prompt,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
            )
        except subprocess.TimeoutExpired:
            return {"answer": "", "seconds": self.timeout_s, "cost_usd": None, "timed_out": True}
        except OSError as exc:
            raise AgentError(f"could not start {self.command[0]!r}: {exc}") from exc
        answer, cost, models = done.stdout, None, []
        try:
            parsed = json.loads(done.stdout)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and "result" in parsed:  # claude --output-format json
            answer, cost = str(parsed["result"]), parsed.get("total_cost_usd")
            models = sorted(parsed.get("modelUsage") or {})
        if done.returncode or (isinstance(parsed, dict) and parsed.get("is_error")):
            said = (answer or done.stderr).strip()[-500:]
            raise AgentError(f"{self.command[0]} exited with {done.returncode}: {said}")
        return {
            "answer": answer,
            "seconds": round(time.monotonic() - started, 1),
            "cost_usd": cost,
            "models": models,
        }


def json_list(answer: str) -> list[dict]:
    blocks = re.findall(r"```(?:json)?\s*(\[.*?\])\s*```", answer, re.DOTALL)
    try:
        found = json.loads(blocks[-1] if blocks else answer)
    except ValueError as exc:
        raise AgentError(f"the agent's findings are not a JSON list: {answer[-300:]!r}") from exc
    return [f for f in found if isinstance(f, dict)]


def database(name: str) -> str:
    return ADMIN_DSN.rsplit("/", 1)[0] + "/" + name


async def _sql(dsn: str, *statements: str) -> str:
    connection = await asyncpg.connect(dsn)
    try:
        for statement in statements:
            await connection.execute(statement)
        return await connection.fetchval("SHOW server_version")
    finally:
        await connection.close()


class Bench:
    """One project, its RaceGuard server and its database. ``make`` writes the
    project and returns its cases; without it, the suite's blinded copy is used."""

    def __init__(self, base: Path, suite: str, make=None) -> None:
        self.suite = suite
        self.original = base / "original"
        self.original.mkdir(parents=True)
        self.dsn = database(DATABASE)
        url = self.dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
        make = make or (blind.build_hard if suite == "hard" else blind.build)
        self.cases = make(self.original, url)
        self.project = base / "shop"
        shutil.copytree(self.original, self.project)
        self.config = load_config(str(self.project / "raceguard.yaml"))
        self.server, _ = build(
            MCPSettings(
                project_root=self.project,
                session_cap=10**6,
                target_cap_per_hour=10**6,
                cloud_api_url=os.environ.get("CLOUD_API_URL", "").rstrip("/"),
                cloud_api_key=os.environ.get("CLOUD_API_KEY", ""),
            )
        )
        self.timings: list[dict] = []
        # One app, one database and one timing run at a time. Agents wait less
        # than they think, so they are what runs in parallel.
        self.lock = threading.Lock()

    def target(self, case: dict):
        return next(
            t for t in self.config.targets if t.route == f"{case['method']} {case['route']}"
        )

    def load(self, source: Path) -> None:
        """Put ``source/app`` in the project, on an empty schema: a patch may add
        a constraint, and create_all does not alter a table that exists."""
        shutil.rmtree(self.project / "app")
        shutil.copytree(source / "app", self.project / "app")
        asyncio.run(_sql(self.dsn, "DROP SCHEMA public CASCADE", "CREATE SCHEMA public"))

    def tool(self, name: str, **arguments) -> dict:
        answer = asyncio.run(self.server.call_tool(name, arguments)).structured_content
        answer = answer["result"] if set(answer) == {"result"} else answer
        self.timings.append({"tool": name, **(answer.get("timings") or {})})
        return answer

    def judge(self, cases: list[dict]) -> dict[str, dict]:
        return judge(self.config, cases, self.dsn)


# --------------------------------------------------------------------------
# Detection
# --------------------------------------------------------------------------


def detect(bench: Bench, mode: str, cases: list[dict], agent: Agent | None) -> dict:
    """{findings, proofs}: what this mode reports, in the evaluator's format."""
    if mode == "baseline_a_llm_only":
        assert agent is not None
        with tempfile.TemporaryDirectory(prefix="shop-") as tmp:
            shutil.copytree(bench.original / "app", Path(tmp) / "app")
            said = agent.ask(FIND_HARD if bench.suite == "hard" else FIND, Path(tmp))
        return {"findings": json_list(said.pop("answer")), "proofs": {}, "agent": said}
    with bench.lock:
        bench.load(bench.original)
        found = bench.tool("analyze_handler")["candidates"]
        rows, proofs = [], {}
        for f in found:
            if len(cases) < len(bench.cases) and not any(evaluator.matches(c, f) for c in cases):
                continue  # --only
            lines = [f[k] for k in ("check_line", "guard_line", "use_line") if f[k]]
            row = {**f, "line_start": min(lines), "line_end": max(lines), "confirmed": False}
            if mode in DELAY_MS:
                result = bench.tool(
                    "verify_finding", finding_id=f["finding_id"], delay_ms=DELAY_MS[mode]
                )
                if result["error"]:
                    raise SystemExit(f"verify_finding failed on the original: {result['error']}")
                if result["classification"] != "CONFIRMED":
                    continue
                row["confirmed"] = True
                proofs.setdefault(f["function_name"], result["proof"])
            rows.append(row)
    return {"findings": rows, "proofs": proofs}


# --------------------------------------------------------------------------
# Repair
# --------------------------------------------------------------------------


def check_patch(bench: Bench, mode: str, case: dict) -> tuple[bool, bool, dict | None]:
    """(stop here, accept it, what to tell the agent) for the loaded patch."""
    if mode == "baseline_b_static_only":
        left = [
            c
            for c in bench.tool("analyze_handler")["candidates"]
            if evaluator.matches(case, c) or c["route"] == case["route"]
        ]
        return not left, not left, {"still_reported": left}
    result = bench.tool("verify_patch", target_id=bench.target(case).id, delay_ms=DELAY_MS[mode])
    if result["error"]:  # the edit left code the tool cannot run
        return False, False, {"error": result["error"]}
    status = result["status"]
    return status == "RESOLVED", status.startswith("RESOLVED"), result["check"]


def diff(before: Path, after: Path) -> str:
    out: list[str] = []
    files = {p.relative_to(d).as_posix() for d in (before, after) for p in d.rglob("app/**/*.py")}
    for name in sorted(files):
        old, new = (
            (d / name).read_text().splitlines(keepends=True) if (d / name).exists() else []
            for d in (before, after)
        )
        out += difflib.unified_diff(old, new, f"a/{name}", f"b/{name}")
    return "".join(out)


def repair(bench: Bench, mode: str, case: dict, found: dict, agent: Agent) -> dict:
    """Up to ATTEMPTS edits of one endpoint, each judged whatever the mode thinks."""
    hint = next((f for f in found["findings"] if evaluator.matches(case, f)), {})
    evidence = found["proofs"].get(case["function_name"]) or hint
    task = FIX.format(
        method=case["method"],
        route=case["route"],
        function=case["function_name"],
        file=case["file_path"],
    )
    prompt = f"{task}\nWhat was found:\n{json.dumps(evidence, indent=1)}\n"
    record: dict = {"id": case["id"], "attempts": [], "accepted": False}
    with tempfile.TemporaryDirectory(prefix="shop-") as tmp:
        workspace = Path(tmp)
        shutil.copytree(bench.original / "app", workspace / "app")
        previous = ""
        for number in range(1, ATTEMPTS + 1):
            said = agent.ask(prompt, workspace)
            patch = diff(bench.original, workspace)
            attempt = {"number": number, "agent": said, "patch": patch}
            with bench.lock:
                bench.load(workspace)
                if mode == "baseline_a_llm_only":  # its own word is all it has
                    stop, accept, feedback = patch == previous and number > 1, True, None
                else:
                    stop, accept, feedback = check_patch(bench, mode, case)
                attempt["check"] = feedback
                attempt["oracle"] = bench.judge([case])[case["id"]]
            record["attempts"].append(attempt)
            record["accepted"] = accept
            if stop:
                break
            previous = patch
            prompt = task + (
                f"\nYou already edited it. That version was checked:\n{json.dumps(feedback, indent=1)}\n"
                if feedback
                else REVIEW
            )
        if record["attempts"][-1]["oracle"]["correct"]:
            with bench.lock:
                target = bench.target(case)
                bench.load(bench.original)
                before = measure(bench.config, target)
                bench.load(workspace)
                record["perf"] = {
                    "before": before.model_dump(),
                    "after": measure(bench.config, target).model_dump(),
                }
    return record


# --------------------------------------------------------------------------
# Incomplete patches, made mechanically
# --------------------------------------------------------------------------


def recheck_patch(app_root: Path, case: dict) -> None:
    """The classic half fix: read and check again right before the write."""
    path = app_root / case["file_path"]
    lines = path.read_text().splitlines(keepends=True)
    handler = next(
        n
        for n in ast.walk(ast.parse("".join(lines)))
        if isinstance(n, ast.AsyncFunctionDef) and n.name == case["function_name"]
    )
    write = next(s for s in handler.body if s.end_lineno >= case["use_line"])
    again = lines[handler.body[0].lineno - 1 : write.lineno - 1]
    if any(a.arg == "session" for a in handler.args.args):
        again.insert(0, "    session.expire_all()\n")  # or the ORM answers from its cache
    lines[write.lineno - 1 : write.lineno - 1] = again
    path.write_text("".join(lines))


def seeded(bench: Bench, case: dict) -> dict:
    with tempfile.TemporaryDirectory(prefix="shop-") as tmp, bench.lock:
        shutil.copytree(bench.original / "app", Path(tmp) / "app")
        recheck_patch(Path(tmp), case)
        bench.load(Path(tmp))
        check = bench.tool("verify_patch", target_id=bench.target(case).id)["check"]
        return {"id": case["id"], "check": check, "oracle": bench.judge([case])[case["id"]]}


# --------------------------------------------------------------------------
# Scores
# --------------------------------------------------------------------------


def rejections(judged: list[dict]) -> dict:
    """Of the wrong patches a burst at natural speed let through, how many did
    the delayed burst catch?"""
    slipped = caught = wrong = 0
    for item in judged:
        verdicts = {
            v["amplify_ms"]: v["classification"] for v in (item["check"] or {}).get("verdicts", [])
        }
        if item["oracle"]["correct"] or not {0, 50} <= set(verdicts):
            continue
        wrong += 1
        if verdicts[0] != "CONFIRMED":
            slipped += 1
            caught += verdicts[50] == "CONFIRMED"
    return {
        "wrong_patches": wrong,
        "passed_delay_0": slipped,
        "of_those_caught_at_delay_50": caught,
        "false_fix_rejection_rate": evaluator.ratio(caught, slipped),
    }


def repair_scores(cases: list[dict], records: list[dict]) -> dict:
    vulnerable = sum(c["is_vulnerable"] for c in cases)

    def passed(k: int) -> int:
        return sum(r["attempts"][:k][-1]["oracle"]["correct"] for r in records)

    accepted = [r for r in records if r["accepted"]]
    wrong = [r["id"] for r in accepted if not r["attempts"][-1]["oracle"]["correct"]]
    ratios = [
        r["perf"]["after"]["p95_ms"] / r["perf"]["before"]["p95_ms"]
        for r in records
        if "perf" in r and r["perf"]["before"]["p95_ms"] and r["perf"]["after"]["p95_ms"]
    ]
    calls = [a["agent"] for r in records for a in r["attempts"]]
    costs = [c["cost_usd"] for c in calls if c["cost_usd"] is not None]
    judged = [a for r in records for a in r["attempts"]]
    return {
        "attempted": len(records),
        "pass_at_1": evaluator.ratio(passed(1), vulnerable),
        "pass_at_3": evaluator.ratio(passed(ATTEMPTS), vulnerable),
        "accepted": len(accepted),
        "accepted_but_wrong": wrong,
        "correct_but_refused": [
            r["id"] for r in records if not r["accepted"] and r["attempts"][-1]["oracle"]["correct"]
        ],
        "false_fixed_rate": evaluator.ratio(len(wrong), len(accepted)),
        "rejections": rejections(judged),
        "p95_ratio_median": round(statistics.median(ratios), 2) if ratios else None,
        "agent_calls": len(calls),
        "agent_seconds_median": statistics.median(c["seconds"] for c in calls) if calls else None,
        "agent_cost_usd": round(sum(costs), 4) if costs else None,
    }


def overhead(timings: list[dict]) -> dict:
    """Median milliseconds per tool call that did that step."""
    out = {}
    for key in ("upload_ms", "delta_sync_ms", "static_ms", "sandbox_boot_ms", "dynamic_ms"):
        spent = [t[key] for t in timings if t.get(key)]
        out[key] = round(statistics.median(spent), 1) if spent else None
    return out


def score(raw: dict, cases: list[dict]) -> dict:
    modes = {}
    for mode, data in raw["modes"].items():
        detection = evaluator.evaluate(cases, data["detection"]["findings"], None)
        if mode not in DELAY_MS:
            detection["exploit_confirmation_rate"] = None  # it proves nothing
        records = list(data["repairs"].values())
        modes[mode] = {
            "detection": detection,
            "repair": repair_scores(cases, records) if raw["agent"] else None,
            "overhead_ms": overhead(data["timings"]),
        }
    partial = list(raw["seeded"].values())
    return {
        "suite": raw.get("suite", "core"),
        **{k: raw[k] for k in ("started", "agent", "environment", "oracle_on_original")},
        "modes": modes,
        "seeded_partial_patches": rejections(partial) if partial else None,
    }


def tables(summary: dict) -> list[tuple[str, str, list[str], list[list[str]]]]:
    pct = evaluator.pct

    def num(value, unit: str = "") -> str:
        return "n/a" if value is None else f"{value:g}{unit}"

    modes = summary["modes"]
    counts = next(iter(modes.values()))["detection"]["confusion"]
    found = [
        ("precision", "Precision"),
        ("recall", "Recall"),
        ("f1", "F1"),
        ("false_positive_rate", "FPR"),
        ("exploit_confirmation_rate", "Confirmed"),
        ("localization_accuracy", "Localized"),
    ]
    out = [
        (
            f"Detection on racebench {summary['suite']}: {counts['tp'] + counts['fn']} vulnerable endpoints, "
            f"{counts['tn'] + counts['fp']} safe controls",
            "detection",
            ["Mode", *(name for _, name in found)],
            [[m, *(pct(d["detection"][k]) for k, _ in found)] for m, d in modes.items()],
        )
    ]
    if summary["agent"]:
        repairs = [(m, d["repair"]) for m, d in modes.items()]
        out.append(
            (
                "Repair, judged independently of the tool that accepted the patch",
                "repair",
                [
                    "Mode",
                    "Pass@1",
                    "Pass@3",
                    "Accepted",
                    "Right but refused",
                    "False-fixed",
                    "Rejected",
                    "p95 ratio",
                ],
                [
                    [
                        m,
                        pct(r["pass_at_1"]),
                        pct(r["pass_at_3"]),
                        str(r["accepted"]),
                        str(len(r["correct_but_refused"])),
                        pct(r["false_fixed_rate"]),
                        pct(r["rejections"]["false_fix_rejection_rate"]),
                        num(r["p95_ratio_median"], "x"),
                    ]
                    for m, r in repairs
                ],
            )
        )
    if partial := summary["seeded_partial_patches"]:
        out.append(
            (
                "Mechanical half fixes: the check repeated right before the write",
                "seeded",
                ["Wrong patches", "Passed at 0 ms", "Of those, caught at 50 ms", "Rejection rate"],
                [
                    [
                        str(partial["wrong_patches"]),
                        str(partial["passed_delay_0"]),
                        str(partial["of_those_caught_at_delay_50"]),
                        pct(partial["false_fix_rejection_rate"]),
                    ]
                ],
            )
        )
    steps = ["upload_ms", "delta_sync_ms", "static_ms", "sandbox_boot_ms", "dynamic_ms"]
    out.append(
        (
            "Median milliseconds per tool call",
            "overhead",
            ["Mode", "Upload", "Delta sync", "Static", "Sandbox boot", "Dynamic"],
            [[m, *(num(d["overhead_ms"][s]) for s in steps)] for m, d in modes.items()],
        )
    )
    return out


def write(out: Path, summary: dict) -> None:
    (out / "ablation_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    agent = f"Agent: `{summary['agent']}`" if summary["agent"] else "No agent: repair was not run."
    built = tables(summary)
    text = [f"# racebench ablation\n\n{summary['started']}. {agent}\n"]
    text += [f"## {title}\n\n{evaluator.md_table(h, rows)}" for title, _, h, rows in built]
    (out / "ablation_tables.md").write_text("\n".join(text))
    (out / "ablation_tables.tex").write_text(
        "\n".join(evaluator.tex_table(t, f"ablation-{n}", h, rows) for t, n, h, rows in built)
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--agent-cmd", default=os.environ.get("RACEBENCH_AGENT_CMD", CLAUDE))
    parser.add_argument("--no-agent", action="store_true", help="skip everything that needs one")
    parser.add_argument("--modes", nargs="+", choices=MODES, default=MODES)
    parser.add_argument("--suite", choices=["core", "hard"], default="core")
    parser.add_argument("--only", nargs="+", help="use only these case ids")
    parser.add_argument("--jobs", type=int, default=4, help="agents working at once")
    parser.add_argument("--agent-timeout", type=int, default=600)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--out", type=Path, help="default: results, or results/hard")
    args = parser.parse_args()

    command = None if args.no_agent else args.agent_cmd
    modes = [m for m in args.modes if command or m != "baseline_a_llm_only"]
    args.out = args.out or blind.ROOT / ("results/hard" if args.suite == "hard" else "results")
    args.out.mkdir(parents=True, exist_ok=True)
    raw_path = args.out / "ablation_raw.json"
    raw: dict = {"suite": args.suite, "agent": command, "modes": {}, "seeded": {}}
    if args.resume and raw_path.exists():
        raw = json.loads(raw_path.read_text())
        if (raw["agent"], raw.get("suite", "core")) != (command, args.suite):
            parser.error(f"{raw_path} was made with another agent or suite: {raw['agent']}")
    saving = threading.Lock()

    def save() -> None:
        with saving:
            raw_path.write_text(json.dumps(raw, indent=1) + "\n")

    agent = Agent(command, args.agent_timeout) if command else None
    with tempfile.TemporaryDirectory(prefix="shop-") as tmp:
        if agent:  # fail on a missing login now, not after a minute of bursts
            agent.ask("Reply with the word ready.", Path(tmp))
        version = asyncio.run(
            _sql(
                ADMIN_DSN,
                f"DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)",
                f"CREATE DATABASE {DATABASE}",
            )
        )
        try:
            bench = Bench(Path(tmp), args.suite)
            cases = [c for c in bench.cases if not args.only or c["id"] in args.only]
            chosen = [c for c in cases if c["is_vulnerable"]]
            raw.setdefault("started", datetime.now(UTC).isoformat(timespec="seconds"))
            raw["environment"] = {
                "raceguard": __version__,
                "postgresql": version,
                "python": platform.python_version(),
                "machine": f"{platform.system()} {platform.machine()}, {os.cpu_count()} cores",
                "cloud": os.environ.get("CLOUD_API_URL") or None,
            }
            if "oracle_on_original" not in raw:
                verdicts = bench.judge(bench.cases)
                odd = [
                    c["id"]
                    for c in bench.cases
                    if verdicts[c["id"]]["correct"] == c["is_vulnerable"]
                ]
                if odd:
                    raise SystemExit(f"the judge disagrees with the manifest on {odd}: {verdicts}")
                raw["oracle_on_original"] = verdicts
            for mode in modes:
                data = raw["modes"].setdefault(mode, {"repairs": {}, "timings": []})
                bench.timings = data["timings"]
                if "detection" not in data:
                    data["detection"] = detect(bench, mode, cases, agent)
                    save()
                elif mode in DELAY_MS and agent:  # the server's "before" numbers died with it
                    detect(bench, mode, cases, agent)
                print(f"{mode}: {len(data['detection']['findings'])} findings", flush=True)
                if agent is None:
                    continue

                def one(case: dict, mode=mode, data=data) -> None:
                    record = repair(bench, mode, case, data["detection"], agent)
                    data["repairs"][case["id"]] = record
                    save()
                    last = record["attempts"][-1]["oracle"]["correct"]
                    print(
                        f"  {case['id']}: {len(record['attempts'])} attempt(s), correct={last}",
                        flush=True,
                    )

                todo = [
                    c
                    for c in chosen
                    if c["id"] not in data["repairs"]
                    and any(evaluator.matches(c, f) for f in data["detection"]["findings"])
                ]
                with ThreadPoolExecutor(args.jobs) as pool:
                    jobs = [pool.submit(one, c) for c in todo]
                    try:
                        for job in jobs:
                            job.result()
                    except BaseException:
                        pool.shutdown(wait=False, cancel_futures=True)
                        raise
            bench.timings = []
            # Repeating the check inside one handler says nothing about multi-file races.
            for case in chosen if args.suite == "core" else []:
                if case["id"] not in raw["seeded"]:
                    raw["seeded"][case["id"]] = seeded(bench, case)
                    save()
        finally:
            asyncio.run(_sql(ADMIN_DSN, f"DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)"))
    summary = score(raw, cases)
    write(args.out, summary)
    print((args.out / "ablation_tables.md").read_text())


if __name__ == "__main__":
    try:
        main()
    except AgentError as exc:
        raise SystemExit(f"stopped: {exc}\nFinished cases are kept; rerun with --resume.") from None
