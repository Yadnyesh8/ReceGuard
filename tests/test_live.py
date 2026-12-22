"""Shared-state detection, guarded-candidate tracking, and the live harness's pure parts."""

from __future__ import annotations

from pathlib import Path

import pytest

from raceguard.config import Target
from raceguard.contracts import CandidateFinding, Confidence, Invariant, TrialRecord
from raceguard.db import DIFF_ROWS, state_diff
from raceguard.errors import TargetConfigError
from raceguard.harness.sandbox import (
    classify,
    inject_delay,
    live_invariant,
    render,
    sandbox_copy,
    widen,
)
from raceguard.patch.strategies import choose
from raceguard.scanner import ScanOptions, scan

HEAD = (
    "import asyncio\n"
    "import time\n"
    "from pathlib import Path\n"
    "from fastapi import APIRouter, HTTPException\n"
    "router = APIRouter()\n"
    "CACHE: dict[str, int] = {}\n"
    "LOCK = asyncio.Lock()\n"
    'SLOTS = Path("/srv/slots")\n\n'
)


def _scan(tmp_path: Path, body: str):
    (tmp_path / "app.py").write_text(HEAD + body)
    return scan([str(tmp_path)], ScanOptions(min_confidence=Confidence.low, root=tmp_path))


BUMP = (
    '@router.post("/counter")\n'
    "async def bump(key: str):\n"
    "    value = CACHE.get(key, 0)\n"
    "    await asyncio.sleep(0)\n"
    "    CACHE[key] = value + 1\n"
    "    return {}\n"
)


def test_async_memory_read_await_write_is_flagged(tmp_path):
    result = _scan(tmp_path, BUMP)
    [finding] = [f for f in result.findings if f.pattern == "async_shared_memory"]
    candidate = CandidateFinding.of(finding)
    assert candidate.bug_class == "async_shared_memory"
    assert candidate.shared_resource == "memory:CACHE"
    assert candidate.function_name == "bump"
    assert (candidate.http_method, candidate.route) == ("POST", "/counter")
    assert candidate.check_line < candidate.use_line


def test_a_shared_lock_moves_the_candidate_to_guarded(tmp_path):
    locked = BUMP.replace(
        "    value = CACHE.get(key, 0)\n    await asyncio.sleep(0)\n    CACHE[key] = value + 1\n",
        "    async with LOCK:\n"
        "        value = CACHE.get(key, 0)\n"
        "        await asyncio.sleep(0)\n"
        "        CACHE[key] = value + 1\n",
    )
    result = _scan(tmp_path, locked)
    assert not [f for f in result.findings if f.pattern == "async_shared_memory"]
    [guarded] = [f for f in result.guarded if f.pattern == "async_shared_memory"]
    assert guarded.suppressed and guarded.guard_found == "lock"


def test_async_memory_with_no_await_in_the_window_is_not_flagged(tmp_path):
    result = _scan(tmp_path, BUMP.replace("    await asyncio.sleep(0)\n", ""))
    assert not [f for f in result.findings if f.pattern == "async_shared_memory"]
    assert "no_await" in result.guarded_by  # recorded as a safe control instead


def test_a_fix_that_relies_on_not_awaiting_is_not_broken_by_the_delay(tmp_path):
    """An injected ``await`` would open the very window the fix closed."""
    result = _scan(tmp_path, BUMP.replace("    await asyncio.sleep(0)\n", ""))
    [finding] = [f for f in result.guarded if f.guard_found == "no_await"]
    assert widen(finding, tmp_path, 50)
    source = (tmp_path / finding.read_site.file).read_text()
    assert '__import__("time").sleep(0.05)' in source and "await __import__" not in source


CLAIM = (
    '@router.post("/claim")\n'
    "async def claim(slot: str):\n"
    "    path = SLOTS / slot\n"
    "    if path.exists():\n"
    '        raise HTTPException(409, "taken")\n'
    "    await asyncio.sleep(0)\n"
    '    path.write_text("x")\n'
    "    return {}\n"
)


def test_exists_then_write_is_file_toctou(tmp_path):
    [finding] = [f for f in _scan(tmp_path, CLAIM).findings if f.pattern == "file_toctou"]
    candidate = CandidateFinding.of(finding)
    assert candidate.bug_class == "file_toctou"
    assert candidate.shared_resource == "file:path"
    assert (candidate.check_line, candidate.use_line) == (13, 16)


def test_exclusive_create_is_a_recognised_guard(tmp_path):
    exclusive = CLAIM.replace(
        '    path.write_text("x")\n', '    with open(path, "x") as fh:\n        fh.write("x")\n'
    )
    result = _scan(tmp_path, exclusive)
    assert not [f for f in result.findings if f.pattern == "file_toctou"]
    assert [f.guard_found for f in result.guarded if f.pattern == "file_toctou"] == [
        "exclusive_create"
    ]


def test_lost_update_names_the_decision_on_the_written_column(tmp_path):
    """Two checks precede the write; the window starts at the one about the
    column being written (booked_by), not at the not-found check."""
    source = (
        '@router.post("/seats/book")\n'
        "async def book_seat(seat_id: int, user_id: int, session):\n"
        "    seat = await session.get(Seat, seat_id)\n"
        "    if seat is None:\n"
        '        raise HTTPException(404, "no seat")\n'
        "    if seat.booked_by is not None:\n"
        '        raise HTTPException(409, "booked")\n'
        "    seat.booked_by = user_id\n"
        "    await session.commit()\n"
        "    return {}\n"
    )
    findings = _scan(tmp_path, source).findings
    assert findings, "a check-then-set on booked_by must be reported"
    assert {f.decision_site.start_line for f in findings if f.decision_site} == {15}


def test_existence_lookup_before_a_unique_insert_is_not_single_use(tmp_path):
    source = (
        '@router.post("/coupons/redeem")\n'
        "async def redeem(code: str, user_id: int, session):\n"
        "    coupon = await session.scalar(select(Coupon).where(Coupon.code == code))\n"
        "    if coupon is None:\n"
        '        raise HTTPException(404, "unknown")\n'
        "    session.add(Redemption(coupon_id=coupon.id, user_id=user_id))\n"
        "    try:\n"
        "        await session.commit()\n"
        "    except IntegrityError:\n"
        '        raise HTTPException(409, "used")\n'
        "    return {}\n"
    )
    assert not [f for f in _scan(tmp_path, source).findings if f.pattern == "single_use"]


def test_delay_is_injected_into_the_sandbox_copy_only(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    original = (
        HEAD
        + BUMP
        + "\ndef sync_bump(key: str):\n    value = CACHE.get(key, 0)\n    CACHE[key] = value + 1\n"
    )
    (project / "app.py").write_text(original)
    with sandbox_copy(project) as copy:
        assert copy != project
        # Later window first, so the earlier insertion does not shift its line.
        assert inject_delay(copy / "app.py", "sync_bump", 19, 50)
        assert inject_delay(copy / "app.py", "bump", 14, 50)
        assert not inject_delay(copy / "app.py", "bump", 99, 50)
        lines = (copy / "app.py").read_text().splitlines()
        assert lines[13].strip() == 'await __import__("asyncio").sleep(0.05)'
        assert lines[14].strip() == "CACHE[key] = value + 1"
        assert lines[19].strip() == '__import__("time").sleep(0.05)'
        assert lines[20].strip() == "CACHE[key] = value + 1"
    assert (project / "app.py").read_text() == original
    assert not copy.exists()


def _widened(project: Path, pattern: str) -> dict[str, list[str]]:
    """file -> its lines in a sandbox copy widened for the project's one finding."""
    result = scan([str(project)], ScanOptions(min_confidence=Confidence.low, root=project))
    [finding] = [f for f in result.findings if f.pattern == pattern]
    with sandbox_copy(project) as copy:
        assert widen(finding, copy, 50)
        return {p.name: p.read_text().splitlines() for p in copy.glob("*.py")}


def _line_after_delay(lines: list[str]) -> str:
    [at] = [i for i, line in enumerate(lines) if "__import__" in line]
    return lines[at + 1].strip()


ROUTE = (
    "import store\n"
    "from fastapi import APIRouter\n"
    "router = APIRouter()\n\n"
    '@router.post("/counter")\n'
    "async def bump(key: str):\n"
    "    value = await store.load(key)\n"
    "    {call}store.save(key, value + 1)\n"
    "    return {{}}\n"
)
STORE = (
    "import asyncio\n"
    "CACHE: dict[str, int] = {{}}\n\n"
    "async def load(key):\n"
    "    value = CACHE.get(key, 0)\n"
    "    await asyncio.sleep(0)\n"
    "    return value\n\n"
    "{kind}def save(key, value):\n"
    "    CACHE[key] = value\n"
)


@pytest.mark.parametrize("sync_helper", [False, True])
def test_the_delay_goes_inside_a_gap_split_across_files(tmp_path, sync_helper):
    """At the write itself, unless sleeping there would block the event loop."""
    (tmp_path / "app.py").write_text(ROUTE.format(call="" if sync_helper else "await "))
    (tmp_path / "store.py").write_text(STORE.format(kind="" if sync_helper else "async "))
    files = _widened(tmp_path, "async_shared_memory")
    where, other = ("app.py", "store.py") if sync_helper else ("store.py", "app.py")
    assert "__import__" not in "".join(files[other])
    assert 'await __import__("asyncio").sleep(0.05)' in "".join(files[where])
    expected = "store.save(key, value + 1)" if sync_helper else "CACHE[key] = value"
    assert _line_after_delay(files[where]) == expected


@pytest.mark.parametrize(
    ("body", "line", "expected"),
    [
        ("    with open(p, 'w') as fh:\n        fh.write('x')\n", 2, "with open(p, 'w') as fh:"),
        ("    save(\n        p,\n        1,\n    )\n", 3, "save("),
        ("    if free(p):\n        save(p)\n", 3, "save(p)"),
    ],
)
def test_the_delay_precedes_the_whole_statement(tmp_path, body, line, expected):
    path = tmp_path / "m.py"
    path.write_text("def claim(p):\n" + body)
    assert inject_delay(path, "claim", line, 50)
    assert _line_after_delay(path.read_text().splitlines()) == expected


def test_the_delay_fits_in_a_one_line_suite(tmp_path):
    path = tmp_path / "m.py"
    path.write_text("async def claim(p):\n    if free(p): await save(p)\n")
    assert inject_delay(path, "claim", 2, 50)
    assert path.read_text().splitlines()[1] == (
        '    if free(p): await __import__("asyncio").sleep(0.05); await save(p)'
    )


def test_a_symlinked_source_file_is_never_written_through(tmp_path):
    shared = tmp_path / "shared.py"
    shared.write_text(HEAD + BUMP)
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text(HEAD + BUMP)
    [finding] = [
        f
        for f in scan([str(project)], ScanOptions(root=project)).findings
        if f.pattern == "async_shared_memory"
    ]
    (project / "app.py").unlink()
    (project / "app.py").symlink_to(shared)
    with sandbox_copy(project) as copy:
        assert widen(finding, copy, 50) is None
    assert shared.read_text() == HEAD + BUMP


def test_state_diff_reports_rows_that_went_and_came():
    before = {"wallets": [{"id": 1, "balance": 100}], "users": [{"id": 1}], "logs": [{"m": "a"}]}
    after = {
        "wallets": [{"id": 1, "balance": 40}],
        "users": [{"id": 1}],
        "logs": [{"m": "a"}, {"m": "a"}],
        "big": [{"id": i} for i in range(DIFF_ROWS + 1)],
        "odd": {"error": "unreadable"},
    }
    assert state_diff(before, after) == {
        "wallets": {
            "rows": [1, 1],
            "removed": [{"id": 1, "balance": 100}],
            "added": [{"id": 1, "balance": 40}],
        },
        "logs": {"rows": [1, 2], "removed": [], "added": [{"m": "a"}]},
        "_not_compared": ["big", "odd"],
    }


def _trial(codes: list[int], violated: bool = False, error: str | None = None) -> TrialRecord:
    return TrialRecord(
        index=0, concurrency=len(codes), status_codes=codes, violated=violated, error=error
    )


@pytest.mark.parametrize(
    ("records", "widened", "expected"),
    [
        ([_trial([200, 200]), _trial([200, 409], violated=True)], True, "CONFIRMED"),
        ([_trial([200, 409]), _trial([200, 409])], True, "FALSE_POSITIVE"),
        ([_trial([200, 409])], False, "FALSE_POSITIVE"),
        ([_trial([400, 400])], True, "INCONCLUSIVE"),
        ([_trial([200, 422])], True, "INCONCLUSIVE"),
        ([_trial([], error="connect refused")], True, "INCONCLUSIVE"),
    ],
)
def test_classification(records, widened, expected):
    assert classify(records, widened=widened)[0] == expected


def test_render_substitutes_the_request_index():
    assert render({"id": "{i}", "name": "user-{i}", "n": 3}, 7) == {
        "id": 7,
        "name": "user-7",
        "n": 3,
    }


def test_live_invariant_needs_something_to_check():
    sql = Invariant(
        kind="conservation",
        table="t",
        predicate="p",
        check_sql="SELECT 1",
        source="config",
        derivation="test",
    )
    target = Target(id="t", route="POST /x")
    assert live_invariant(target, sql) is sql
    with pytest.raises(TargetConfigError):
        live_invariant(target, None)
    single = live_invariant(Target(id="t", route="POST /x", max_successes=1), None)
    assert single.kind == "single_use" and "at most 1" in single.predicate


@pytest.mark.parametrize(
    ("pattern", "strategy"),
    [("async_shared_memory", "asyncio_lock"), ("file_toctou", "exclusive_create")],
)
def test_new_patterns_have_a_remediation(tmp_path, pattern, strategy):
    findings = _scan(tmp_path, BUMP + "\n" + CLAIM).findings
    [finding] = [f for f in findings if f.pattern == pattern]
    assert choose(finding).strategy == strategy
