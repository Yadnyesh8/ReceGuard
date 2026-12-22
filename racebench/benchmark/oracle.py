"""Is this version of the app right? Decided without RaceGuard's scanner or verdicts.

An endpoint passes when requests sent one at a time are answered as before, and
its invariant holds in bursts at natural speed and with slow I/O.
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import asyncpg
import httpx

from benchmark.runner import run_case
from benchmark.sequences import SEQUENCES
from raceguard.config import Config
from raceguard.errors import RaceGuardError
from raceguard.harness.sandbox import booted, sandbox_copy


async def _functional(client: httpx.AsyncClient, case: dict) -> str | None:
    (await client.post("/admin/reset")).raise_for_status()
    steps = [(p, {}, code) for p, code in case.get("sequence", [])] or [
        step[1:] for step in SEQUENCES[case["id"]]
    ]
    for payload, headers, expected in steps:
        answer = await client.post(case["route"], json=payload, headers=headers)
        if answer.status_code != expected:
            return f"{payload} returned {answer.status_code}, expected {expected}"
    return None


async def _judge(base: str, dsn: str, cases: list[dict], runs: int, slow: bool, out: dict) -> None:
    limits = httpx.Limits(max_connections=100, max_keepalive_connections=100)
    db = await asyncpg.connect(dsn)
    try:
        async with httpx.AsyncClient(base_url=base, limits=limits, timeout=60) as client:
            await asyncio.gather(*(client.get("/health") for _ in range(30)))
            for case in cases:
                verdict = out[case["id"]]
                try:
                    if not slow:
                        verdict["functional_error"] = await _functional(client, case)
                    burst = await run_case(client, db, case, runs)
                except (httpx.HTTPError, asyncpg.PostgresError, KeyError, ValueError) as exc:
                    verdict["functional_error"] = f"{type(exc).__name__}: {exc}"
                    continue
                verdict["slow_broken" if slow else "natural_broken"] = burst["broken_runs"]
    finally:
        await db.close()


def judge(config: Config, cases: list[dict], dsn: str, *, runs: int = 3) -> dict[str, dict]:
    """case id -> {correct, functional_error, natural_broken, slow_broken}"""
    out: dict[str, dict] = {
        c["id"]: {"functional_error": None, "natural_broken": None, "slow_broken": None}
        for c in cases
    }
    for slow in (False, True):
        with sandbox_copy(config.root) as root:
            boots = config.model_copy(deep=True)
            if slow:
                shutil.copy(Path(__file__).with_name("slow_io.py"), root / "slow_io.py")
                boots.app.module = "slow_io:app"
            try:
                with booted(boots, root) as base:
                    asyncio.run(_judge(base, dsn, cases, runs, slow, out))
            except RaceGuardError as exc:
                for verdict in out.values():
                    verdict["functional_error"] = verdict["functional_error"] or exc.message
    for verdict in out.values():
        held = verdict["natural_broken"] == 0 and verdict["slow_broken"] == 0
        verdict["correct"] = held and verdict["functional_error"] is None
    return out
