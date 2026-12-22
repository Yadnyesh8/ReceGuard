"""Fire barrier-synchronised bursts at every case and check its invariant against real state."""

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from pathlib import Path

import asyncpg
import httpx

GROUND_TRUTH = Path(__file__).with_name("ground_truth.json")
DSN = os.environ.get("RACEBENCH_DSN", "postgresql://racebench:racebench@localhost:55432/racebench")


def render(payload: dict, i: int) -> dict:
    """`"{i}"` becomes the integer i; `{i}` inside a longer string becomes its digits."""
    return json.loads(json.dumps(payload).replace('"{i}"', str(i)).replace("{i}", str(i)))


def body_of(response: httpx.Response):
    try:
        return response.json()
    except ValueError:
        return response.text


async def burst(client: httpx.AsyncClient, case: dict) -> list[tuple[int, object]]:
    """Last-byte sync: every request sends all but its final byte, waits on the
    barrier, then all final bytes go out together. The server starts no handler
    until a body is complete, so the handlers start within microseconds of each
    other instead of being spread over the client's send loop."""
    n = case["concurrency_level"]
    barrier = asyncio.Barrier(n)

    async def one(i: int):
        body = json.dumps(render(case["request_payload"], i)).encode()

        async def held_back():
            yield body[:-1]
            await barrier.wait()
            yield body[-1:]

        headers = {"content-type": "application/json", "content-length": str(len(body))}
        response = await client.request(
            case["method"],
            case["route"],
            content=held_back(),
            headers=headers | case.get("request_headers", {}),
        )
        return response.status_code, body_of(response)

    return await asyncio.gather(*(one(i) for i in range(1, n + 1)))


async def invariant(case: dict, responses, client, db) -> tuple[bool, str]:
    spec = case["invariant"]
    successes = [body for status, body in responses if status == 200]
    if spec["kind"] == "sql":
        row = await db.fetchrow(spec["query"])
        return row["held"], row["observed"]
    if spec["kind"] == "max_successes":
        return len(successes) <= spec["max"], f"successes={len(successes)} limit={spec['max']}"
    if spec["kind"] in ("memory", "counter"):
        value = (await client.get(spec.get("path", "/admin/state"))).json()[spec["key"]]
        return value == len(successes), f"counter={value} successes={len(successes)}"
    path = Path(spec["path"])
    content = path.read_text() if path.exists() else None
    held = len(successes) <= 1 and all(body["claimant"] == content for body in successes)
    return held, f"successes={len(successes)} file={content!r}"


async def run_case(client, db, case: dict, runs: int) -> dict:
    results = []
    for _ in range(runs):
        (await client.post("/admin/reset")).raise_for_status()
        responses = await burst(client, case)
        held, observed = await invariant(case, responses, client, db)
        statuses = Counter(str(status) for status, _ in responses)
        results.append({"statuses": dict(sorted(statuses.items())), "held": held, "observed": observed})
    broken = sum(not r["held"] for r in results)
    verdict = "BROKEN" if broken else "HELD"
    expected = "BROKEN" if case["is_vulnerable"] else "HELD"
    return {
        "id": case["id"],
        "name": case["name"],
        "route": case["route"],
        "is_vulnerable": case["is_vulnerable"],
        "verdict": verdict,
        "expected": expected,
        "as_expected": verdict == expected,
        "broken_runs": broken,
        "runs": results,
    }


def table(report: dict) -> str:
    rows = [f"{'id':4} {'case':28} {'statuses':24} {'broken':7} {'verdict':7} expected"]
    for c in report["cases"]:
        statuses = Counter()
        for r in c["runs"]:
            statuses.update(r["statuses"])
        status_text = " ".join(f"{k}x{v}" for k, v in sorted(statuses.items()))
        mark = "" if c["as_expected"] else "  <-- unexpected"
        rows.append(
            f"{c['id']:4} {c['name'][:28]:28} {status_text:24} "
            f"{c['broken_runs']}/{len(c['runs']):<5} {c['verdict']:7} {c['expected']}{mark}"
        )
    s = report["summary"]
    rows.append(
        f"\nvulnerable broken: {s['vulnerable_broken']}/{s['vulnerable']}   "
        f"safe held: {s['safe_held']}/{s['safe']}   widen_ms={report['widen_ms']}"
    )
    return "\n".join(rows)


async def main_async(args) -> dict:
    cases = json.loads(Path(args.ground_truth).read_text())
    if args.only:
        cases = [c for c in cases if c["id"] in args.only]
    limits = httpx.Limits(max_connections=100, max_keepalive_connections=100)
    async with httpx.AsyncClient(base_url=args.base_url, limits=limits, timeout=30) as client:
        health = (await client.get("/health")).json()
        # Open the keep-alive connections before the first barrier, so the
        # burst is not serialised behind TCP handshakes.
        await asyncio.gather(*(client.get("/health") for _ in range(30)))
        db = await asyncpg.connect(args.dsn)
        try:
            results = [await run_case(client, db, case, args.runs) for case in cases]
        finally:
            await db.close()
    vulnerable = [c for c in results if c["is_vulnerable"]]
    safe = [c for c in results if not c["is_vulnerable"]]
    return {
        "base_url": args.base_url,
        "runs_per_case": args.runs,
        "widen_ms": health.get("widen_ms"),
        "summary": {
            "vulnerable": len(vulnerable),
            "vulnerable_broken": sum(c["verdict"] == "BROKEN" for c in vulnerable),
            "safe": len(safe),
            "safe_held": sum(c["verdict"] == "HELD" for c in safe),
        },
        "cases": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--ground-truth", default=str(GROUND_TRUTH))
    parser.add_argument("--dsn", default=DSN)
    parser.add_argument("--out", default="results/baseline_run.json")
    parser.add_argument("--only", action="append", help="run one case id; repeatable")
    args = parser.parse_args()
    report = asyncio.run(main_async(args))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(table(report))
    print(f"\nwrote {out}")
    sys.exit(0 if all(c["as_expected"] for c in report["cases"]) else 1)


if __name__ == "__main__":
    main()
