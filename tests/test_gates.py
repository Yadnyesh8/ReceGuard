"""The closed loop on a real app and a real PostgreSQL: one race, one patch at a
time, and the status each patch deserves."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import requires_docker

from raceguard.contracts import PerfSample
from raceguard.harness import gates
from raceguard.harness.gates import _lost_requests, compare
from raceguard.mcp.server import build
from raceguard.mcp.settings import MCPSettings

WALLETS = Path(__file__).parent / "fixtures" / "wallets"

CHECK = "        if balance < amount:\n            raise InsufficientFunds\n"
SAVE = "        await self.repo.save(wallet_id, balance - amount, amount)\n"
BODY = f"        balance = await self.repo.balance(wallet_id)\n{CHECK}{SAVE}"
WRITE = """        await self.session.execute(
            update(Wallet).where(Wallet.id == wallet_id).values(balance=balance)
        )
"""

# name -> [(file, old, new)]
PATCHES: dict[str, list[tuple[str, str, str]]] = {
    "lazy": [
        (
            "main.py",
            "    service = WalletService(session)\n",
            '    if body.amount > 50:\n        raise HTTPException(400, "too much")\n'
            "    service = WalletService(session)\n",
        )
    ],
    "check twice": [
        (
            "service.py",
            SAVE,
            f"        balance = await self.repo.balance(wallet_id)\n{CHECK}{SAVE}",
        )
    ],
    "atomic update": [
        (
            "service.py",
            BODY,
            "        if not await self.repo.save(wallet_id, amount):\n"
            "            raise InsufficientFunds\n",
        ),
        (
            "repo.py",
            "self, wallet_id: int, balance: int, amount: int) -> None",
            "self, wallet_id: int, amount: int) -> bool",
        ),
        (
            "repo.py",
            WRITE,
            """        taken = await self.session.execute(
            update(Wallet)
            .where(Wallet.id == wallet_id, Wallet.balance >= amount)
            .values(balance=Wallet.balance - amount)
        )
        if taken.rowcount == 0:
            return False
""",
        ),
        (
            "repo.py",
            "        await self.session.commit()\n",
            "        await self.session.commit()\n        return True\n",
        ),
    ],
    "row lock": [
        ("repo.py", "Wallet.id == wallet_id))\n", "Wallet.id == wallet_id).with_for_update())\n")
    ],
    "unreadable fix": [
        ("service.py", BODY, "        await self.repo.run(wallet_id, amount)\n"),
        (
            "repo.py",
            "    async def save(",
            """    async def run(self, wallet_id: int, amount: int) -> None:
        async with engine.connect() as raw:
            step = getattr(raw, "exec_driver_sql")
            await step(QUERIES["take"], (amount, wallet_id))
            await raw.commit()

    async def save(""",
        ),
        (
            "repo.py",
            "class WalletRepo:",
            """QUERIES = {
    "take": "WITH taken AS (UPDATE wallets SET balance = balance - $1 "
    "WHERE id = $2 AND balance >= $1 RETURNING id) "
    "INSERT INTO withdrawals (wallet_id, amount) SELECT id, $1 FROM taken"
}


class WalletRepo:""",
        ),
    ],
    "global lock": [
        (
            "service.py",
            "\n\nclass WalletService:",
            "\n\nLOCK = asyncio.Lock()\n\n\nclass WalletService:",
        ),
        ("service.py", "from repo import", "import asyncio\n\nfrom repo import"),
        (
            "service.py",
            BODY,
            "        async with LOCK:\n" + "".join(f"    {line}\n" for line in BODY.splitlines()),
        ),
    ],
}


def patched(project: Path, name: str) -> None:
    for file in WALLETS.glob("*.*"):
        shutil.copy(file, project / file.name)
    for file, old, new in PATCHES[name]:
        source = (project / file).read_text()
        assert source.count(old) == 1, (name, file, old)
        (project / file).write_text(source.replace(old, new))


@pytest.fixture(scope="module")
def loop(tmp_path_factory):
    """(call a tool, project, verify_finding's answer) for the unpatched app."""
    from testcontainers.postgres import PostgresContainer

    project = tmp_path_factory.mktemp("gates") / "wallets"
    shutil.copytree(WALLETS, project, ignore=shutil.ignore_patterns("__pycache__"))
    server, _ = build(MCPSettings(project_root=project, session_cap=99, target_cap_per_hour=99))

    def call(name: str, **arguments) -> dict:
        answer = asyncio.run(server.call_tool(name, arguments)).structured_content
        return answer["result"] if set(answer) == {"result"} else answer

    with (
        PostgresContainer("postgres:16-alpine", driver=None) as postgres,
        pytest.MonkeyPatch.context() as env,
    ):
        env.setenv("DATABASE_URL", postgres.get_connection_url())
        [candidate] = [
            c for c in call("analyze_handler")["candidates"] if c["route"] == "/wallets/withdraw"
        ]
        yield call, project, call("verify_finding", finding_id=candidate["finding_id"])


@requires_docker
@pytest.mark.docker
def test_the_unpatched_endpoint_is_confirmed_with_a_full_proof(loop):
    _, _, found = loop
    assert found["classification"] == "CONFIRMED", found
    proof = found["proof"]
    assert proof["call_chain"] == [
        "main.py:withdraw",
        "service.py:WalletService.withdraw",
        "repo.py:WalletRepo.balance",
        "repo.py:WalletRepo.save",
    ]
    assert proof["check_snippet"].startswith("return await self.session.scalar(")
    assert proof["use_line"] > proof["check_line"]
    assert proof["http_status_counts"]["200"] > 3
    assert proof["expected_state"] == "balance plus withdrawals stays at 100"
    assert proof["expected_state"] in proof["violated_invariant"]
    assert proof["actual_state"]["violating_rows"]
    fixes = {o["remediation"]: o for o in proof["remediations"]}
    assert {"atomic_conditional_update", "pessimistic_row_lock"} <= set(fixes)
    assert "Wallet.balance >= amount" in fixes["atomic_conditional_update"]["example"]
    assert found["perf"]["succeeded"] == found["perf"]["requests"] == 75


@requires_docker
@pytest.mark.docker
@pytest.mark.parametrize(
    ("patch", "status", "failed"),
    [
        ("lazy", "FUNCTIONAL_REGRESSION", {"static", "quality"}),
        ("check twice", "STILL_VULNERABLE", {"static", "invariant"}),
        ("unreadable fix", "INCONCLUSIVE", {"static"}),
        ("atomic update", "RESOLVED", set()),
        ("row lock", "RESOLVED", set()),
        ("global lock", "RESOLVED_WITH_PERF_WARNING", {"quality"}),
    ],
)
def test_each_patch_gets_the_status_it_deserves(loop, patch, status, failed):
    call, project, _ = loop
    patched(project, patch)
    answer = call("verify_patch", target_id="withdraw")
    assert answer["status"] == status, answer
    check = answer["check"]
    assert {g["name"] for g in check["gates"] if not g["passed"]} == failed
    if status == "FUNCTIONAL_REGRESSION":
        assert check["sanity_status"] == 400 and check["verdicts"] == []
        return
    if status == "INCONCLUSIVE":  # correct code, but nowhere known to put the delay
        assert [v["classification"] for v in check["verdicts"]] == ["FALSE_POSITIVE"]
        return
    natural, widened = check["verdicts"]
    assert (natural["amplify_ms"], natural["total_trials"]) == (0, 3)
    if patch == "check twice":
        assert (widened["amplify_ms"], widened["classification"]) == (50, "CONFIRMED")
    if status.startswith("RESOLVED"):
        assert (widened["amplify_ms"], widened["classification"]) == (50, "FALSE_POSITIVE")
        perf = check["perf"]
        for sample in (perf["before"], perf["after"]):
            assert 0 < sample["p50_ms"] <= sample["p95_ms"] and sample["throughput_rps"] > 0
        assert perf["perf_overhead_ratio"] > 0
        assert perf["serialized"] == (patch == "global lock")


def _sample(**changes) -> PerfSample:
    base = {
        "sequential": [200, 200, 409],
        "concurrency": 15,
        "requests": 75,
        "succeeded": 75,
        "throughput_rps": 500.0,
        "p50_ms": 10.0,
        "p95_ms": 20.0,
        "distinct_keys": True,
    }
    return PerfSample(**{**base, **changes})


def test_the_ratio_is_the_worse_of_latency_and_throughput():
    before = _sample()
    assert compare(before, _sample(p95_ms=60.0), False).perf_overhead_ratio == 3.0
    assert compare(before, _sample(throughput_rps=100.0), False).perf_overhead_ratio == 5.0
    other = compare(before, _sample(distinct_keys=False), None)
    assert other.perf_overhead_ratio is None and "perf_payload" in other.detail
    assert "run verify_finding" in compare(None, before, None).detail


@pytest.mark.parametrize(
    ("p95s", "status", "calls"),
    [
        ([60.0, 21.0], "RESOLVED", 2),  # a spike
        ([60.0, 61.0, 62.0], "RESOLVED_WITH_PERF_WARNING", 3),  # really slower
    ],
)
def test_a_slow_result_is_measured_again_before_it_counts(monkeypatch, p95s, status, calls):
    samples = [_sample(p95_ms=p) for p in p95s]
    held = SimpleNamespace(classification="FALSE_POSITIVE", notes=["held"], amplify_ms=0)
    monkeypatch.setattr(gates, "measure", lambda *_, **__: samples.pop(0))
    monkeypatch.setattr(gates, "verify_live", lambda *_, **__: held)
    monkeypatch.setattr(gates, "serialized", lambda *_, **__: False)
    target = SimpleNamespace(id="t", finding_id=None, concurrency=15)
    guard = SimpleNamespace(guard_found="atomic_expression")
    check = gates.verify_patch(None, target, [], [guard], None, before=_sample())
    assert (check.status, len(p95s) - len(samples)) == (status, calls)


def test_requests_that_worked_before_must_still_work():
    before = _sample()
    assert _lost_requests(before, _sample()) is None
    assert _lost_requests(before, _sample(sequential=[200, 200, 200])) is None
    assert "request 2" in (_lost_requests(before, _sample(sequential=[200, 409, 409])) or "")
    assert "unrelated keys" in (_lost_requests(before, _sample(succeeded=5)) or "")
    assert "returned 400" in (_lost_requests(None, _sample(sequential=[400])) or "")
