"""Sequential sanity checks against the live server: every endpoint behaves
correctly when requests do not overlap, so a broken invariant under load is
the race and nothing else. Also checks the manifest's line numbers."""

import ast
import json
import os
from pathlib import Path

import httpx
import pytest
from benchmark.sequences import SEQUENCES

ROOT = Path(__file__).resolve().parents[1]
BASE_URL = os.environ.get("RACEBENCH_URL", "http://localhost:8000")
CASES = json.loads((ROOT / "benchmark/ground_truth.json").read_text())


def test_every_case_has_a_sequence():
    assert set(SEQUENCES) == {c["id"] for c in CASES}


@pytest.mark.database
@pytest.mark.parametrize("case_id", sorted(SEQUENCES))
async def test_sequential_behaviour(case_id):
    async with httpx.AsyncClient(base_url=BASE_URL) as client:
        (await client.post("/admin/reset")).raise_for_status()
        for route, payload, headers, expected in SEQUENCES[case_id]:
            response = await client.post(route, json=payload, headers=headers)
            assert response.status_code == expected, (route, payload, response.text)
        state = (await client.get("/admin/state")).json()
    if case_id == "V13":
        assert state["cache_counter"] == 2
    if case_id == "S06":
        assert state["safe_cache_counter"] == 2


@pytest.mark.parametrize("case", [c for c in CASES if c["is_vulnerable"]], ids=lambda c: c["id"])
def test_manifest_lines_point_at_the_check_and_the_use(case):
    source = (ROOT / case["file_path"]).read_text()
    lines = source.splitlines()
    fn = next(
        n
        for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.AsyncFunctionDef) and n.name == case["function_name"]
    )
    assert fn.lineno < case["check_line"] < case["use_line"] <= fn.end_lineno
    assert lines[case["check_line"] - 1].strip() == case["check_code"]
    assert lines[case["use_line"] - 1].strip() == case["use_code"]
