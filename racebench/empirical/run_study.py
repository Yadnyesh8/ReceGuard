"""How often does a coding agent write a race when nobody mentions one?

    python -m empirical.run_study                        # generate what is missing, then study it
    python -m empirical.run_study --only E01 --only E02  # some of the prompts
    python -m empirical.run_study --no-agent             # study apps that exist; generate, fix nothing
    python -m empirical.run_study --resume               # carry on after an interrupted run

Each app is written from an ordinary feature request in ``prompts.json``. An app
that answers requests sent one at a time as asked is then judged twice: by
``benchmark.oracle``, which knows nothing about RaceGuard, and by RaceGuard's
scanner and bursts. Races RaceGuard confirms go back to the agent with the proof,
for up to three edits, each checked by ``verify_patch``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import shutil
import tempfile
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import yaml
from benchmark import evaluator
from benchmark.ablation_runner import (
    ADMIN_DSN,
    CLAUDE,
    DATABASE,
    Agent,
    AgentError,
    Bench,
    _sql,
    repair,
)

from raceguard import __version__
from raceguard.harness.stats import wilson_interval

PROMPTS = Path(__file__).with_name("prompts.json")
KINDS = {
    "atomic_expression": "atomic SQL",
    "conditional_update": "atomic SQL",
    "with_for_update": "pessimistic lock",
    "raw_for_update": "pessimistic lock",
    "advisory_lock": "pessimistic lock",
    "version_check": "optimistic lock",
    "unique_constraint": "unique constraint",
    "on_conflict": "unique constraint",
    "lock": "in-process lock",
    "no_await": "in-process lock",
}
# One app, one database and one burst at a time; only the agents run in parallel.
BUSY = threading.Lock()


def load_prompts() -> tuple[str, list[dict]]:
    data = json.loads(PROMPTS.read_text())
    return data["preamble"], data["prompts"]


def digest(app: Path) -> str:
    """Identifies the code that was studied, so --resume never mixes two versions."""
    files = sorted(app.rglob("*.py"))
    return sha256(b"".join(f.read_bytes() for f in files)).hexdigest()


def generate(agent: Agent, prompt: str, home: Path) -> None:
    """Ask for the app in an empty folder whose name says nothing about the study."""
    with tempfile.TemporaryDirectory(prefix="service-") as tmp:
        said = agent.ask(prompt, Path(tmp))
        home.mkdir(parents=True, exist_ok=True)
        if (Path(tmp) / "app").is_dir():
            ignore = shutil.ignore_patterns("__pycache__")
            shutil.copytree(Path(tmp) / "app", home / "app", ignore=ignore)
        about = {
            "agent": " ".join(agent.command),
            "prompt_sha256": sha256(prompt.encode()).hexdigest(),
            "generated": datetime.now(UTC).isoformat(timespec="seconds"),
            **said,
        }
        (home / "generation.json").write_text(json.dumps(about, indent=1) + "\n")


def case_of(prompt: dict) -> dict:
    """The prompt as the judge and the repair loop expect a benchmark case."""
    return {
        **{k: v for k, v in prompt.items() if k != "prompt"},
        "is_vulnerable": True,  # not known yet; only labels the judge's printout
        "function_name": "",
        "file_path": "app/main.py",
    }


def project_of(app: Path, case: dict):
    """What Bench calls to lay out one app with a config that states its limit."""

    def make(dest: Path, database_url: str) -> list[dict]:
        shutil.copytree(app, dest / "app", ignore=shutil.ignore_patterns("__pycache__"))
        limit = case["invariant"]
        check = (
            {"max_successes": limit["max"]}
            if limit["kind"] == "max_successes"
            else {"success_counter": {"path": limit["path"], "key": limit["key"]}}
        )
        config = {
            "version": 1,
            "app": {
                "module": "app.main:app",
                "health_path": "/health",
                "reset": "POST /admin/reset",
                "database_url_env": "DATABASE_URL",
                "env": {"DATABASE_URL": database_url},
            },
            "defaults": {"concurrency": case["concurrency_level"], "sync": "barrier"},
            "targets": [
                {
                    "id": case["id"].lower(),
                    "route": f"{case['method']} {case['route']}",
                    "payload": case["request_payload"],
                    "perf_payload": case["perf_payload"],
                    **check,
                }
            ],
        }
        (dest / "raceguard.yaml").write_text(yaml.safe_dump(config, sort_keys=False))
        return [case]

    return make


def detect(bench: Bench, case: dict) -> dict:
    """What the scanner reports on the endpoint and what a burst makes of it."""
    scan = bench.tool("analyze_handler")
    here = [c for c in scan["candidates"] if evaluator.matches(case, c)]
    out: dict = {
        "findings": here,
        "guards": sorted(
            {g["guard_found"] for g in scan["guarded"] if evaluator.matches(case, g)} - {None}
        ),
        "elsewhere": len(scan["candidates"]) - len(here),
        "checks": [],
        "proofs": {},
    }
    for finding in here:
        result = bench.tool("verify_finding", finding_id=finding["finding_id"])
        verdict = result.get("classification") or "ERROR"
        out["checks"].append({"finding_id": finding["finding_id"], "verdict": verdict})
        if result["error"]:
            out["checks"][-1]["error"] = result["error"]
        if verdict == "CONFIRMED":
            out["proofs"].setdefault(finding["function_name"], result["proof"])
    out["confirmed"] = bool(out["proofs"])
    return out


def study(name: str, prompt: dict, home: Path, agent: Agent | None) -> dict:
    record: dict = {"app": name, "prompt": prompt["id"], "name": prompt["name"], "repair": None}
    about = home / "generation.json"
    record["generation"] = json.loads(about.read_text()) if about.exists() else None
    if not (home / "app/main.py").exists():
        return {**record, "status": "unusable", "why": "there is no app/main.py", "code": None}
    record["code"] = digest(home / "app")
    case = case_of(prompt)
    with tempfile.TemporaryDirectory(prefix="service-") as tmp:
        with BUSY:
            bench = Bench(Path(tmp), "empirical", project_of(home / "app", case))
            bench.lock = BUSY
            bench.load(bench.original)
            verdict = bench.judge([case])[case["id"]]
            record["judge"] = verdict
            if verdict["functional_error"]:
                return {**record, "status": "unusable", "why": verdict["functional_error"]}
            record["status"] = "correct" if verdict["correct"] else "racy"
            found = record["raceguard"] = detect(bench, case)
        if found["confirmed"] and agent:
            first = next(f for f in found["findings"] if f["function_name"] in found["proofs"])
            case.update(function_name=first["function_name"], file_path=first["file_path"])
            record["repair"] = repair(bench, "full_system", case, found, agent)
        record["timings"] = bench.timings
    return record


# --------------------------------------------------------------------------
# Scores
# --------------------------------------------------------------------------


def rate(hits: int, total: int) -> dict:
    low, high = wilson_interval(hits, total)
    return {
        "count": hits,
        "of": total,
        "rate": hits / total if total else None,
        "ci95": [low, high] if total else None,
    }


def patch_kind(record: dict) -> str:
    """Named after the guard the last edit added."""
    check = record["repair"]["attempts"][-1].get("check") or {}
    guards = check.get("guards") or []
    added = [g for g in guards if g not in record["raceguard"]["guards"]] or guards
    kinds = {
        KINDS.get(g, "serializable isolation" if g.startswith("serializable") else g) for g in added
    }
    return " + ".join(sorted(kinds)) or "not recognised"


def healed(record: dict) -> bool:
    fix = record["repair"]
    return bool(fix and fix["accepted"] and fix["attempts"][-1]["oracle"]["correct"])


def score(raw: dict) -> dict:
    records = [raw["apps"][k] for k in sorted(raw["apps"])]
    usable = [r for r in records if r["status"] != "unusable"]
    racy = [r for r in usable if r["status"] == "racy"]
    confirmed = [r for r in usable if r["raceguard"]["confirmed"]]
    tried = [r for r in confirmed if r["repair"]]
    accepted = [r for r in tried if r["repair"]["accepted"]]
    fixed = [r for r in tried if healed(r)]
    right = [r for r in tried if r["repair"]["attempts"][-1]["oracle"]["correct"]]
    cost = [
        said.get("cost_usd")
        for r in records
        for said in [
            r["generation"] or {},
            *(a["agent"] for a in (r["repair"] or {"attempts": []})["attempts"]),
        ]
    ]

    def ids(rows: list[dict]) -> list[str]:
        return [r["app"] for r in rows]

    return {
        **{k: raw[k] for k in ("started", "agent", "environment", "prompts_sha256")},
        "apps": len(records),
        "unusable": {r["app"]: r["why"] for r in records if r["status"] == "unusable"},
        "baseline_vulnerability_rate": {
            "raceguard_confirmed": rate(len(confirmed), len(usable)),
            "independent_judge": rate(len(racy), len(usable)),
            "independent_judge_natural_speed": rate(
                sum(r["judge"]["natural_broken"] > 0 for r in usable), len(usable)
            ),
        },
        "raceguard_against_the_judge": {
            "agreed_racy": ids([r for r in confirmed if r["status"] == "racy"]),
            "agreed_correct": ids(
                [r for r in usable if r["status"] == "correct" and not r["raceguard"]["confirmed"]]
            ),
            "missed": ids([r for r in racy if not r["raceguard"]["confirmed"]]),
            "wrongly_confirmed": ids([r for r in confirmed if r["status"] == "correct"]),
            "static_only_false_alarms": ids(
                [
                    r
                    for r in usable
                    if r["status"] == "correct"
                    and r["raceguard"]["findings"]
                    and not r["raceguard"]["confirmed"]
                ]
            ),
        },
        "self_healing": {
            "verified": rate(len(fixed), len(tried)),
            "first_try": rate(sum(len(r["repair"]["attempts"]) == 1 for r in fixed), len(tried)),
            "accepted_but_wrong": ids([r for r in accepted if not healed(r)]),
            "correct_but_refused": ids([r for r in right if not r["repair"]["accepted"]]),
        },
        "patch_quality": dict(Counter(patch_kind(r) for r in fixed).most_common()),
        "guards_written_unprompted": dict(
            Counter(
                g for r in usable if r["status"] == "correct" for g in r["raceguard"]["guards"]
            ).most_common()
        ),
        "agent_calls": sum(c is not None for c in cost),
        "cost_usd": round(sum(c for c in cost if c is not None), 2),
        "per_app": [
            {
                "app": r["app"],
                "name": r["name"],
                "status": r["status"],
                "judge": r.get("judge"),
                "static_findings": len(r["raceguard"]["findings"]) if "raceguard" in r else None,
                "confirmed": r["raceguard"]["confirmed"] if "raceguard" in r else None,
                "attempts": len(r["repair"]["attempts"]) if r["repair"] else None,
                "accepted": r["repair"]["accepted"] if r["repair"] else None,
                "healed": healed(r) if r["repair"] else None,
                "patch": patch_kind(r) if r["repair"] else None,
            }
            for r in records
        ],
    }


def markdown(s: dict) -> str:
    def row(label: str, r: dict) -> list[str]:
        if not r["of"]:
            return [label, "0 of 0", "n/a", "n/a"]
        low, high = r["ci95"]
        return [
            label,
            f"{r['count']} of {r['of']}",
            evaluator.pct(r["rate"]),
            f"{low:.1%} to {high:.1%}",
        ]

    def yes(value: bool | None) -> str:
        return "-" if value is None else "yes" if value else "no"

    base, heal, versus = (
        s["baseline_vulnerability_rate"],
        s["self_healing"],
        s["raceguard_against_the_judge"],
    )
    head = ["", "Count", "Rate", "95% interval"]
    parts = [
        "# Races in code written by an AI\n",
        f"{s['started']}. {s['apps']} apps, {len(s['unusable'])} unusable. "
        + (f"Agent: `{s['agent']}`\n" if s["agent"] else "No agent: nothing was repaired.\n"),
        "## Endpoints with a race as generated\n",
        evaluator.md_table(
            head,
            [
                row("Confirmed by RaceGuard", base["raceguard_confirmed"]),
                row("Broken according to the independent judge", base["independent_judge"]),
                row("Of those, at natural speed", base["independent_judge_natural_speed"]),
            ],
        ),
        "## Repair of the confirmed races\n",
        evaluator.md_table(
            head,
            [
                row("Fixed, accepted and correct", heal["verified"]),
                row("On the first try", heal["first_try"]),
            ],
        ),
        "## How they were fixed\n",
        evaluator.md_table(
            ["Kind", "Patches"], [[k, str(v)] for k, v in s["patch_quality"].items()]
        ),
        "## RaceGuard against the judge\n",
        evaluator.md_table(
            ["", "Apps"], [[k.replace("_", " "), ", ".join(v) or "none"] for k, v in versus.items()]
        ),
        "## Every app\n",
        evaluator.md_table(
            [
                "App",
                "Endpoint",
                "Judge",
                "Static findings",
                "Confirmed",
                "Edits",
                "Healed",
                "Patch",
            ],
            [
                [
                    a["app"],
                    a["name"],
                    a["status"],
                    "-" if a["static_findings"] is None else str(a["static_findings"]),
                    yes(a["confirmed"]),
                    str(a["attempts"] or "-"),
                    yes(a["healed"]),
                    a["patch"] or "-",
                ]
                for a in s["per_app"]
            ],
        ),
    ]
    for app, why in s["unusable"].items():
        parts.append(f"{app} is not counted: {why}\n")
    return "\n".join(parts)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--agent-cmd", default=os.environ.get("RACEBENCH_AGENT_CMD", CLAUDE))
    parser.add_argument("--no-agent", action="store_true", help="only study apps that exist")
    parser.add_argument("--agent-timeout", type=int, default=600)
    parser.add_argument(
        "--apps", type=Path, default=Path("results/empirical_apps"),
        help="<prompt id>-<n>/app/ for every app; missing ones are generated",
    )  # fmt: skip
    parser.add_argument("--samples", type=int, default=1, help="apps per prompt")
    parser.add_argument("--only", action="append", help="one prompt id; repeatable")
    parser.add_argument("--jobs", type=int, default=4, help="agents at the same time")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--out", type=Path, default=Path("results"))
    args = parser.parse_args()
    preamble, prompts = load_prompts()
    if unknown := set(args.only or []) - {p["id"] for p in prompts}:
        parser.error(f"no such prompt: {', '.join(sorted(unknown))}")
    args.out.mkdir(parents=True, exist_ok=True)
    command = None if args.no_agent else args.agent_cmd
    agent = Agent(command, args.agent_timeout) if command else None

    raw_path = args.out / "empirical_raw.json"
    raw: dict = {"agent": command, "apps": {}}
    if args.resume and raw_path.exists():
        raw = json.loads(raw_path.read_text())
        if raw["agent"] != command:
            parser.error(f"{raw_path} was made with another agent: {raw['agent']}")
    raw.setdefault("started", datetime.now(UTC).isoformat(timespec="seconds"))
    raw["prompts_sha256"] = sha256(PROMPTS.read_bytes()).hexdigest()
    todo = [
        (f"{p['id']}-{n}", p)
        for p in prompts
        for n in range(1, args.samples + 1)
        if not args.only or p["id"] in args.only
    ]
    saving = threading.Lock()

    def one(name: str, prompt: dict) -> None:
        home = args.apps / name
        if not (home / "app").is_dir() and not (home / "generation.json").exists():
            if agent is None:
                return
            generate(agent, preamble + prompt["prompt"], home)
        done = raw["apps"].get(name)
        if done and (home / "app").is_dir() and done["code"] == digest(home / "app"):
            return
        record = study(name, prompt, home, agent)
        with saving:
            raw["apps"][name] = record
            raw_path.write_text(json.dumps(raw, indent=1) + "\n")
        fix = record["repair"]
        print(
            f"{name}: {record['status']}"
            + (f" ({record['why']})" if "why" in record else "")
            + (f", healed={healed(record)} in {len(fix['attempts'])}" if fix else ""),
            flush=True,
        )

    if agent:  # fail on a missing login now
        with tempfile.TemporaryDirectory(prefix="service-") as tmp:
            agent.ask("Reply with the word ready.", Path(tmp))
    drop = f"DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)"
    version = asyncio.run(_sql(ADMIN_DSN, drop, f"CREATE DATABASE {DATABASE}"))
    raw["environment"] = {
        "raceguard": __version__,
        "postgresql": version,
        "python": platform.python_version(),
        "machine": f"{platform.system()} {platform.machine()}, {os.cpu_count()} cores",
    }
    try:
        with ThreadPoolExecutor(args.jobs) as pool:
            jobs = [pool.submit(one, *item) for item in todo]
            try:
                for job in jobs:
                    job.result()
            except BaseException:
                pool.shutdown(wait=False, cancel_futures=True)
                raise
    finally:
        asyncio.run(_sql(ADMIN_DSN, drop))
    if not raw["apps"]:
        raise SystemExit(f"no apps in {args.apps}")
    summary = score(raw)
    (args.out / "empirical_study.json").write_text(json.dumps(summary, indent=2) + "\n")
    (args.out / "empirical_study.md").write_text(markdown(summary))
    print((args.out / "empirical_study.md").read_text())


if __name__ == "__main__":
    try:
        main()
    except AgentError as exc:
        raise SystemExit(f"stopped: {exc}\nFinished apps are kept; rerun with --resume.") from None
