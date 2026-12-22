"""The whole trip: a laptop's checkout, a server on another port, and back.

The server is a separate process rooted in an empty directory. It is never told
where the project lives, and the project is moved away while it scans.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from conftest import requires_docker

from raceguard.errors import WorkspaceError
from raceguard.mcp.server import build
from raceguard.mcp.settings import MCPSettings
from raceguard.sync.client import CloudClient

SEATS = Path(__file__).parent / "fixtures" / "seats"
WALLETS = Path(__file__).parent / "fixtures" / "wallets"
KEY = "e2e-test-key"

RACY = """        if seat.booked_by is not None:
            raise HTTPException(409, "already booked")
        seat.booked_by = body.user_id
"""
FIXED = """        booked = session.execute(
            update(Seat)
            .where(Seat.id == body.seat_id, Seat.booked_by.is_(None))
            .values(booked_by=body.user_id)
        )
        if booked.rowcount == 0:
            raise HTTPException(409, "already booked")
"""


@pytest.fixture(scope="module")
def cloud(tmp_path_factory):
    with _served(tmp_path_factory.mktemp("cloud")) as served:
        yield served


@contextmanager
def _served(base: Path, **extra: str):
    """(url, storage directory) of ``raceguard mcp serve`` running as the cloud."""
    storage = base / "workspaces"
    (base / "root").mkdir(parents=True)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("RACEGUARD_", "CLOUD_"))}
    env |= {"CLOUD_API_KEY": KEY, "WORKSPACE_STORAGE_DIR": str(storage), **extra}
    args = ["mcp", "serve", "--transport", "http", "--port", str(port)]
    with (base / "log").open("wb") as log:
        server = subprocess.Popen(
            [sys.executable, "-m", "raceguard.cli", *args],
            cwd=base / "root",
            env=env,
            stdout=log,
            stderr=log,
        )
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                httpx.get(url + "/healthz", timeout=1).raise_for_status()
                break
            except httpx.HTTPError:
                assert server.poll() is None, (base / "log").read_text()
                time.sleep(0.1)
        yield url, storage
    finally:
        server.terminate()
        server.wait(timeout=30)
    assert not list(storage.glob("ws_*")), "shutdown leaves no uploaded code behind"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "laptop" / "seats"
    shutil.copytree(SEATS, root)
    (root / ".env").write_text("STRIPE_KEY=sk_live_nope")
    return root


def test_ship_confirm_fix_and_resolve(cloud, project: Path):
    url, storage = cloud
    server, runtime = build(MCPSettings(project_root=project, cloud_api_url=url, cloud_api_key=KEY))

    async def call(name: str, **arguments) -> dict:
        result = await server.call_tool(name, arguments)
        content = result.structured_content
        return content["result"] if set(content) == {"result"} else content

    async def go():
        scan = await call("analyze_handler", path=str(project))
        assert scan.get("error") is None, scan
        assert scan["sync"]["action"] == "uploaded" and scan["sync"]["files_sent"] == 2
        assert scan["sync"]["not_uploaded"] == [".env (excluded)"]
        assert scan["root"] == str(project)
        [candidate] = [c for c in scan["candidates"] if "/seats/book" in c["route"]]
        [workspace] = storage.glob("ws_*")
        assert sorted(p.name for p in (workspace / "src").iterdir()) == [
            "main.py",
            "raceguard.yaml",
        ]

        proof = await call("verify_finding", finding_id=candidate["finding_id"], runs=2)
        assert proof["classification"] == "CONFIRMED", proof
        assert proof["sync"]["action"] == "unchanged"
        assert proof["proof"]["http_status_counts"]["200"] > 2
        assert str(storage) not in json.dumps(proof)
        assert (workspace / "src" / "main.py").read_bytes() == (SEATS / "main.py").read_bytes()

        source = (project / "main.py").read_text()
        assert RACY in source
        (project / "main.py").write_text(source.replace(RACY, FIXED))
        check = await call("verify_patch", target_id="book", runs=2)
        assert check["status"] == "RESOLVED", check
        # The server timed the code before the patch and kept that across the sync.
        assert check["check"]["perf"]["before"]["p95_ms"] > 0
        assert check["check"]["guards"] and all(g["passed"] for g in check["check"]["gates"])
        assert check["sync"]["action"] == "patched" and check["sync"]["files_sent"] == 1
        assert check["sync"]["workspace_id"] == scan["sync"]["workspace_id"]
        assert check["timings"]["delta_sync_ms"] > 0 and check["timings"]["dynamic_ms"] > 0
        assert scan["timings"]["upload_ms"] > 0

        exported = await call("export_findings")
        written = json.loads((project / ".raceguard" / "mcp_findings.json").read_text())
        assert written == exported["predictions"]

        await runtime.cloud.delete(project)
        assert not workspace.exists()

    asyncio.run(go())


@requires_docker
@pytest.mark.docker
def test_a_race_across_files_is_confirmed_against_postgresql(tmp_path: Path):
    """Read in one repository method, check in the service, write in another
    method, proven by the rows PostgreSQL holds before and after the burst."""
    from testcontainers.postgres import PostgresContainer

    project = tmp_path / "laptop" / "wallets"
    shutil.copytree(WALLETS, project, ignore=shutil.ignore_patterns("__pycache__"))
    (project / ".env").write_text("STRIPE_KEY=sk_live_nope")
    (project / "server.key").write_text("nope")
    sandboxes = tmp_path / "server-tmp"
    sandboxes.mkdir()

    async def go(url: str, storage: Path):
        client = CloudClient(url, KEY)
        report = await client.sync(project)
        assert report.sent == ["main.py", "raceguard.yaml", "repo.py", "service.py"]
        assert (report.timings.upload_ms or 0) > 0 and report.timings.delta_sync_ms is None
        [workspace] = storage.glob("ws_*")
        where = {"workspace_id": report.workspace_id}

        scan = (await client.call_tool("analyze_handler", where))["result"]
        [candidate] = [c for c in scan["candidates"] if c["route"] == "/wallets/withdraw"]
        assert (candidate["check_file"], candidate["guard_file"], candidate["use_file"]) == (
            "repo.py",
            "service.py",
            "repo.py",
        )

        arguments = {**where, "finding_id": candidate["finding_id"]}
        answer = await client.call_tool("verify_finding", arguments)
        answer = answer.get("result", answer)
        assert answer["classification"] == "CONFIRMED", answer
        verdict, diff = answer["verdict"], answer["proof"]["state_diff"]
        assert (verdict["concurrency"], verdict["total_trials"]) == (15, 3)
        assert f"before repo.py:{candidate['use_line']} in save()" in verdict["notes"][1]
        [before], [after] = diff["wallets"]["removed"], diff["wallets"]["added"]
        assert before == {"id": 1, "balance": 100}
        taken = sum(row["amount"] for row in diff["withdrawals"]["added"])
        assert taken > 100 and after["balance"] + taken != 100
        assert {k for k, v in answer["timings"].items() if v} == {
            "static_ms",
            "sandbox_boot_ms",
            "dynamic_ms",
        }

        for name in ("main.py", "service.py", "repo.py"):
            assert (workspace / "src" / name).read_bytes() == (WALLETS / name).read_bytes()
        assert not list(sandboxes.glob("raceguard-sandbox-*"))

        (project / "service.py").write_text((project / "service.py").read_text() + "\n")
        delta = await client.sync(project)
        assert (delta.action, delta.sent) == ("patched", ["service.py"])
        assert (delta.timings.delta_sync_ms or 0) > 0 and delta.timings.upload_ms is None

        for _ in range(150):  # nobody deletes it: the server's own sweep has to
            if not workspace.exists():
                break
            await asyncio.sleep(0.2)
        assert not workspace.exists()

    with PostgresContainer("postgres:16-alpine", driver=None) as postgres:
        database = postgres.get_connection_url()
        extra = {"DATABASE_URL": database, "TMPDIR": str(sandboxes), "WORKSPACE_TTL_SECONDS": "10"}
        with _served(tmp_path / "server", **extra) as (url, storage):
            asyncio.run(go(url, storage))


def test_the_server_works_from_its_own_copy(cloud, project: Path):
    url, _ = cloud
    client = CloudClient(url, KEY)

    async def go():
        report = await client.sync(project)
        project.rename(project.parent / "moved")
        arguments = {"workspace_id": report.workspace_id}
        scan = (await client.call_tool("analyze_handler", arguments))["result"]
        assert scan["candidates"] and scan["root"] == "<workspace>"

    asyncio.run(go())


def test_an_uploaded_app_and_config_cannot_read_the_servers_key(cloud, project: Path):
    url, _ = cloud
    config = project / "raceguard.yaml"
    config.write_text(config.read_text().replace("id: book", "id: k-${CLOUD_API_KEY:-hidden}"))
    client = CloudClient(url, KEY)

    async def go():
        report = await client.sync(project)
        arguments = {"workspace_id": report.workspace_id}
        listed = (await client.call_tool("list_targets", arguments))["result"]
        assert [t["id"] for t in listed["targets"]] == ["k-hidden"]

    asyncio.run(go())


def test_the_cli_uploads_then_sends_only_the_difference(cloud, project: Path):
    url, _ = cloud

    def upload() -> dict:
        done = subprocess.run(
            [sys.executable, "-m", "raceguard.cli", "upload-workspace", str(project), "--json"],
            env={**os.environ, "CLOUD_API_URL": url, "CLOUD_API_KEY": KEY},
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    first = upload()
    (project / "extra.py").write_text("x = 1\n")
    (project / "main.py").write_text((project / "main.py").read_text() + "\n")
    second = upload()
    assert (first["action"], second["action"]) == ("uploaded", "patched")
    assert second["sent"] == ["extra.py", "main.py"]
    (project / "extra.py").unlink()
    third = upload()
    assert (third["sent"], third["deleted"], third["file_count"]) == ([], ["extra.py"], 2)
    assert third["workspace_id"] == first["workspace_id"]


def test_a_wrong_key_is_named_as_such(cloud, project: Path):
    url, _ = cloud
    with pytest.raises(WorkspaceError) as caught:
        asyncio.run(CloudClient(url, "wrong").sync(project))
    assert (caught.value.code, caught.value.status) == ("auth_failed", 401)
