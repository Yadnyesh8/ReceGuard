"""The AI-code study on real PostgreSQL, with a scripted author in place of an LLM.

Needs raceguard installed (use the repository's own environment) and the
compose database running.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("raceguard")

from empirical.run_study import load_prompts

ROOT = Path(__file__).resolve().parents[1]
# Any of these would tell the author what the study is looking for.
HINT = re.compile(
    r"concurren|race|\block|atomic|simultan|parallel|transaction|same time|at once|idempoten"
    r"|double|isolation|consisten|retry|retries|constraint|for update|thread|worker",
    re.IGNORECASE,
)


def test_no_prompt_hints_at_what_is_measured():
    preamble, prompts = load_prompts()
    assert len({p["id"] for p in prompts}) == len({p["route"] for p in prompts}) == 12
    for text in (preamble, *(p["prompt"] for p in prompts)):
        assert not HINT.search(text), HINT.search(text)
    for p in prompts:
        assert f"{p['method']} {p['route']} " in p["prompt"]


def test_every_limit_is_one_the_burst_can_break():
    for p in load_prompts()[1]:
        if p["invariant"]["kind"] == "max_successes":
            assert p["concurrency_level"] > p["invariant"]["max"], p["id"]
        assert "{i}" in json.dumps(p["perf_payload"]), p["id"]


@pytest.mark.database
def test_the_study_end_to_end(tmp_path):
    author = f"{sys.executable} {ROOT / 'tests/scripted_author.py'}"
    command = [sys.executable, "-m", "empirical.run_study", "--agent-cmd", author]
    command += ["--apps", str(tmp_path / "apps"), "--out", str(tmp_path)]
    command += [a for p in ("E01", "E02", "E08") for a in ("--only", p)]
    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=240)
    assert done.returncode == 0, done.stderr[-2000:]
    study = json.loads((tmp_path / "empirical_study.json").read_text())
    assert list(study["unusable"]) == ["E02-1"]  # answers 201, so it is not counted
    base = study["baseline_vulnerability_rate"]
    for source in ("raceguard_confirmed", "independent_judge"):
        assert (base[source]["count"], base[source]["of"]) == (1, 2)
    assert study["raceguard_against_the_judge"]["agreed_correct"] == ["E08-1"]
    assert study["guards_written_unprompted"] == {"unique_constraint": 1}
    healing = study["self_healing"]
    assert (healing["verified"]["count"], healing["verified"]["of"]) == (1, 1)
    assert study["patch_quality"] == {"pessimistic lock": 1}
    assert "flash sale checkout" in (tmp_path / "empirical_study.md").read_text()
