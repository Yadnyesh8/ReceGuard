"""Record everything the website quotes, from real runs, into web/static/proof.json.

    .venv/bin/python web/record_proof.py     # needs Docker, about three minutes

Nothing on the site is typed in by hand: the race timings come from demo/'s plain
HTTP buyers, the findings and diffs from the MCP tools, the gate from `raceguard ci`.
"""

from __future__ import annotations

import asyncio
import json
import platform
import re
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "demo"))

import concurrent_buyers  # noqa: E402

import demo  # noqa: E402
from raceguard import __version__  # noqa: E402
from raceguard.mcp.server import build  # noqa: E402
from raceguard.mcp.settings import MCPSettings  # noqa: E402

OUT = REPO / "web" / "static" / "proof.json"
BUYERS = 10
ORDERS = "shop/routes/orders.py"

timings: list[dict] = []
_plain_buy = concurrent_buyers._buy


async def _timed_buy(client, path, body):
    start = time.perf_counter()
    status = await _plain_buy(client, path, body)
    timings.append({"start": start, "end": time.perf_counter(), "status": status})
    return status


concurrent_buyers._buy = _timed_buy


def rush(base_url: str, dsn: str) -> dict:
    timings.clear()
    outcome = concurrent_buyers.order_item(base_url, dsn, BUYERS)
    zero = min(t["start"] for t in timings)
    return {
        "accepted": outcome.accepted,
        "sold": outcome.rows,
        "stock": outcome.stock,
        "requests": [
            {
                "start_ms": round((t["start"] - zero) * 1000, 2),
                "end_ms": round((t["end"] - zero) * 1000, 2),
                "status": t["status"],
            }
            for t in timings
        ],
    }


def rounds(dsn: str) -> list[dict]:
    with demo.shop_server(dsn) as base_url:
        rush(base_url, dsn)  # warm the connection pool; not recorded
        return [rush(base_url, dsn) for _ in range(demo.ROUNDS)]


def one_at_a_time(dsn: str) -> str:
    """Ordinary checkout tests against whatever handler the workspace holds."""
    with demo.shop_server(dsn) as base_url:
        tests = Path(__file__).with_name("checkout_test.py")
        result = subprocess.run(
            [demo.BIN / "pytest", "-v", "-p", "no:cacheprovider", tests],
            env=demo.app_env(SHOP_URL=base_url, SHOP_DSN=dsn), capture_output=True, text=True,
        )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    return re.search(r"\d+ passed", result.stdout).group()


def verify() -> list[dict]:
    """Both phases against the vulnerable handler, and the HTML report of them."""
    raceguard = demo.BIN / "raceguard"
    options = {"cwd": demo.WORKSPACE, "env": demo.app_env(), "capture_output": True, "text": True}
    subprocess.run([raceguard, "verify", "--target", "purchase"], **options)
    report = OUT.with_name("report.html")
    subprocess.run([raceguard, "report", "--format", "html", "-o", report], check=True, **options)
    shown = subprocess.run([raceguard, "report", "--format", "json"], check=True, **options)
    return json.loads(shown.stdout)["verdicts"]


def git(*args: str) -> None:
    identity = ("-c", "user.name=demo", "-c", "user.email=demo@example.com")
    subprocess.run(["git", *identity, *args], cwd=demo.WORKSPACE, check=True, capture_output=True)


def gate(vulnerable: str) -> dict:
    """`raceguard ci` on a change that puts the race back into a patched repository."""
    git("commit", "-qam", "patched")
    (demo.WORKSPACE / ORDERS).write_text(vulnerable)
    git("commit", "-qam", "race reintroduced")
    result = subprocess.run(
        [demo.BIN / "raceguard", "ci", "--base", "HEAD~1", "--changed-only",
         "--sarif", "", "--summary", "summary.md", "--no-hygiene"],
        cwd=demo.WORKSPACE, env=demo.app_env(), capture_output=True, text=True,
    )  # fmt: skip
    summary = (demo.WORKSPACE / "summary.md").read_text()
    return {"exit": result.returncode, "stdout": result.stdout, "summary": summary}


async def agent() -> dict:
    """The same calls an agent makes, against the unmodified example."""
    mcp, _ = build(MCPSettings(project_root=demo.SOURCE, verify_enabled=False))

    async def call(name: str, **arguments) -> dict:
        result = await mcp.call_tool(name, arguments)
        data = getattr(result, "structured_content", None) or result[1]
        return data.get("result", data)

    scan = await call("analyze_handler")
    fixes = {f["id"]: await call("suggest_fix", finding_id=f["id"]) for f in scan["findings"]}
    scan["root"] = "examples/shop"
    return {"scan": scan, "fixes": fixes}


def main() -> None:
    demo.preflight()
    demo.prepare_workspace()
    vulnerable = (demo.WORKSPACE / ORDERS).read_text()
    with demo.postgres() as dsn:
        tests = one_at_a_time(dsn)
        before = rounds(dsn)
        verdicts = verify()
        applied = subprocess.run(
            [demo.BIN / "raceguard", "fix", "--target", "purchase", "--apply"],
            cwd=demo.WORKSPACE, env=demo.app_env(), capture_output=True, text=True,
        )  # fmt: skip
        # The CLI keeps stdout for the diff and reports the outcome on stderr.
        outcome = re.search(
            r"applied: .*?passed", " ".join((applied.stdout + applied.stderr).split())
        )
        assert outcome, applied.stdout + applied.stderr
        assert (demo.WORKSPACE / ORDERS).read_text() != vulnerable
        after = rounds(dsn)
    proof = {
        "recorded": date.today().isoformat(),
        "version": __version__,
        "machine": f"{platform.system()} {platform.machine()}",
        "buyers": BUYERS,
        "tests": tests,
        "before": before,
        "after": after,
        "verify": verdicts,
        "applied": outcome.group(),
        "ci": gate(vulnerable),
        "agent": asyncio.run(agent()),
    }
    OUT.write_text(json.dumps(proof, indent=1) + "\n")
    oversold = [sum(r["sold"] > 1 for r in side) for side in (before, after)]
    print(f"oversold: {oversold[0]}/{len(before)} before, {oversold[1]}/{len(after)} after")


if __name__ == "__main__":
    main()
