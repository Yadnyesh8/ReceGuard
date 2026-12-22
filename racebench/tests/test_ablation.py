"""The ablation runner on real PostgreSQL, with a scripted agent in place of an LLM.

Needs raceguard installed (use the repository's own environment) and the
compose database running.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("raceguard")

from benchmark import blind, evaluator
from benchmark.ablation_runner import Agent, AgentError, json_list, rejections, repair_scores
from hard_fixes import FIXES, apply

ROOT = Path(__file__).resolve().parents[1]


def run(out: Path, *args: str, agent: str) -> subprocess.CompletedProcess:
    command = [sys.executable, "-m", "benchmark.ablation_runner", "--out", str(out), *args]
    env = {**os.environ, "RACEBENCH_AGENT_CMD": agent}
    return subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)


def test_the_blinded_copy_points_at_the_same_code(tmp_path):
    cases = blind.build(tmp_path, "postgresql+asyncpg://db/x")
    for file in ("app/routers/store.py", "app/routers/partner.py"):
        here = [c["is_vulnerable"] for c in cases if c["file_path"] == file]
        assert (len(here), sum(here)) == (10, 7)  # so the file says nothing about the answer
    for case in cases:
        lines = (tmp_path / case["file_path"]).read_text().splitlines()
        assert any(f"def {case['function_name']}(" in line for line in lines), case["id"]
        if case["is_vulnerable"]:
            assert lines[case["check_line"] - 1].strip() == case["check_code"]
            assert lines[case["use_line"] - 1].strip() == case["use_code"]
    assert "postgresql+asyncpg://db/x" in (tmp_path / "raceguard.yaml").read_text()


def test_the_hard_manifest_points_at_the_code(tmp_path):
    cases = blind.build_hard(tmp_path, "postgresql+asyncpg://db/x")
    assert len({c["function_name"] for c in cases}) == len(cases) == 15
    for case in (c for c in cases if c["is_vulnerable"]):
        for end in ("check", "guard", "use"):
            lines = (tmp_path / case[f"{end}_file"]).read_text().splitlines()
            assert lines[case[f"{end}_line"] - 1].strip() == case[f"{end}_code"], case["id"]


def test_a_correct_fix_of_a_hard_race_clears_the_static_gate(tmp_path):
    from raceguard.scanner import ScanOptions, scan

    for case_id in FIXES:
        root = tmp_path / case_id
        root.mkdir()
        (case,) = (c for c in blind.build_hard(root, "db") if c["id"] == case_id)
        apply(root, case_id)
        result = scan([root / "app"], ScanOptions(root=root))
        assert not [f.explanation for f in result.findings if case["route"] in f.route], case_id
        assert [f for f in result.guarded if case["route"] in f.route], case_id


def test_an_agent_that_cannot_run_is_not_scored(tmp_path):
    failed = json.dumps({"result": "not logged in", "is_error": True})
    with pytest.raises(AgentError, match="not logged in"):
        Agent(f"echo '{failed}'", 10).ask("", tmp_path)
    with pytest.raises(AgentError, match="could not start"):
        Agent("no-such-agent", 10).ask("", tmp_path)
    with pytest.raises(AgentError, match="not a JSON list"):
        json_list("I found nothing.")
    assert json_list('```json\n[{"a": 1}]\n```') == [{"a": 1}]


def test_only_a_wrong_patch_that_passed_at_zero_counts_as_slipped():
    def item(at_0: str, at_50: str, correct: bool) -> dict:
        verdicts = [
            {"amplify_ms": 0, "classification": at_0},
            {"amplify_ms": 50, "classification": at_50},
        ]
        return {"check": {"verdicts": verdicts}, "oracle": {"correct": correct}}

    held, broke = "FALSE_POSITIVE", "CONFIRMED"
    items = [
        item(held, broke, False),
        item(held, held, False),
        item(broke, broke, False),
        item(held, held, True),
        {"check": None, "oracle": {"correct": False}},
    ]
    assert rejections(items) == {
        "wrong_patches": 3,
        "passed_delay_0": 2,
        "of_those_caught_at_delay_50": 1,
        "false_fix_rejection_rate": 0.5,
    }


def test_a_right_patch_the_mode_refused_is_reported():
    attempt = {
        "check": None,
        "oracle": {"correct": True},
        "agent": {"seconds": 1, "cost_usd": None},
    }
    scores = repair_scores(
        [{"is_vulnerable": True}], [{"id": "V14", "accepted": False, "attempts": [attempt]}]
    )
    assert scores["correct_but_refused"] == ["V14"] and scores["accepted_but_wrong"] == []
    assert (scores["pass_at_1"], scores["false_fixed_rate"]) == (1.0, None)


def test_latex_escapes_names_and_percent_signs():
    table = evaluator.tex_table("100% a_b", "x", ["Mode", "FPR"], [["full_system", "5.0%"]])
    assert r"full\_system & 5.0\% \\" in table and r"\caption{100\% a\_b}" in table


@pytest.mark.database
def test_all_four_modes_end_to_end(tmp_path):
    agent = f"{sys.executable} {ROOT / 'tests/scripted_agent.py'}"
    done = run(tmp_path, "--only", "V01", "S01", agent=agent)
    assert done.returncode == 0, done.stdout + done.stderr
    summary = json.loads((tmp_path / "ablation_summary.json").read_text())
    modes = summary["modes"]

    alone = modes["baseline_a_llm_only"]
    assert alone["detection"]["confusion"] == {"tp": 1, "fp": 1, "tn": 0, "fn": 0}
    assert alone["repair"]["pass_at_3"] == 0.0
    assert alone["repair"]["accepted_but_wrong"] == ["V01"]
    for name in ("baseline_b_static_only", "baseline_c_naive_burst", "full_system"):
        assert modes[name]["detection"]["confusion"] == {"tp": 1, "fp": 0, "tn": 1, "fn": 0}
        repair = modes[name]["repair"]
        assert (repair["pass_at_1"], repair["pass_at_3"]) == (0.0, 1.0), name
        assert repair["accepted_but_wrong"] == [] and repair["p95_ratio_median"] > 0
    assert modes["full_system"]["detection"]["exploit_confirmation_rate"] == 1.0
    assert modes["full_system"]["repair"]["rejections"]["wrong_patches"] == 1
    assert summary["seeded_partial_patches"]["wrong_patches"] == 1
    assert "Pass@3" in (tmp_path / "ablation_tables.md").read_text()
    assert r"\toprule" in (tmp_path / "ablation_tables.tex").read_text()

    # Nothing is left to do, so a second run calls no agent for a repair.
    again = run(tmp_path, "--only", "V01", "S01", "--resume", agent=agent)
    assert again.returncode == 0 and "attempt(s)" not in again.stdout
    other = run(tmp_path, "--resume", agent="another-agent")
    assert other.returncode == 2 and "another agent" in other.stderr
