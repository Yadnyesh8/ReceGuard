"""The keyless server: connect, send code, get findings. And what strangers can't do."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest
from test_mcp import _App

from raceguard.errors import ConfigError, WorkspaceError
from raceguard.mcp import http, isolate
from raceguard.mcp.settings import MCPSettings

SEATS = (Path(__file__).parent / "fixtures" / "seats" / "main.py").read_text()
FILES = [{"path": "main.py", "content": SEATS}]


def _public(tmp_path: Path) -> MCPSettings:
    settings = MCPSettings.from_env(
        {
            "RACEGUARD_MCP_TRANSPORT": "http",
            "RACEGUARD_MCP_HOST": "0.0.0.0",
            "RACEGUARD_MCP_PUBLIC": "true",
            "RACEGUARD_MCP_TOKENS": "left-over:verify",
            "RACEGUARD_MCP_ROOT": str(tmp_path),
            "WORKSPACE_STORAGE_DIR": str(tmp_path / "cloud"),
        }
    )
    settings.validate()
    return settings


async def _call(app: _App, name: str, **arguments):
    answer = await app.rpc("tools/call", {"name": name, "arguments": arguments}, token=None)
    assert answer.status_code == 200, answer.text
    content = answer.json()["result"]["structuredContent"]
    return content["result"] if set(content) == {"result"} else content


def test_a_client_with_no_key_scans_its_code_and_gets_a_fix(tmp_path: Path):
    async def go():
        async with _App(_public(tmp_path)) as app:
            scan = await _call(app, "analyze_handler", files=FILES)
            [found] = scan["candidates"]
            assert scan["root"] == "<workspace>" and found["file_path"] == "main.py"
            fix = await _call(app, "suggest_fix", finding_id=found["finding_id"], files=FILES)
            assert fix["diff"], fix

            sent = await _call(app, "upload_workspace", files=FILES)
            again = await _call(app, "analyze_handler", workspace_id=sent["workspace_id"])
            assert again["candidates"] == scan["candidates"]
            assert str(tmp_path) not in str(again)

    asyncio.run(go())


def test_only_tools_that_read_sent_code_are_offered(tmp_path: Path):
    async def go():
        async with _App(_public(tmp_path)) as app:
            listed = (await app.rpc("tools/list", token=None)).json()["result"]["tools"]
            assert {t["name"] for t in listed} == {
                "analyze_handler",
                "check_hygiene",
                "get_finding",
                "suggest_fix",
                "upload_workspace",
                "update_workspace_files",
            }
            resources = (await app.rpc("resources/list", token=None)).json()["result"]["resources"]
            assert resources == []
            # Not this server's own directory passed off as the visitor's project.
            assert (await _call(app, "analyze_handler"))["code"] == "no_code"
            assert (await app.client.post("/v1/workspaces/upload")).status_code == 401

    asyncio.run(go())


def test_the_servers_environment_and_disk_stay_private(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://real:hunter2@db/prod")
    config = "version: 1\napp: {module: 'main:app'}\ntargets:\n" + (
        "  - {id: 'x-${DATABASE_URL:-nothing}', route: POST /seats/book, max_successes: 1}\n"
    )
    files = [*FILES, {"path": "raceguard.yaml", "content": config}]

    async def go():
        async with _App(_public(tmp_path)) as app:
            for path in ("/etc", "../..", str(tmp_path)):
                refused = await _call(app, "analyze_handler", files=files, path=path)
                assert "error" in refused and "findings" not in refused
            for name in ("analyze_handler", "check_hygiene"):
                assert "hunter2" not in str(await _call(app, name, files=files))

    asyncio.run(go())
    source = tmp_path / "src"
    source.mkdir()
    (source / "raceguard.yaml").write_text(config)
    listed = isolate.run(source, "list_targets", {})
    assert listed["result"]["targets"][0]["id"] == "x-nothing"
    assert os.environ["DATABASE_URL"].endswith("prod")


def test_a_file_written_to_hang_the_scanner_is_cut_off(tmp_path: Path):
    slow = SEATS + "\n@app.post('/z')\ndef z():\n    x = a" + ".b()" * 20000 + "\n"
    (tmp_path / "main.py").write_text(slow)
    began = time.monotonic()
    with pytest.raises(WorkspaceError) as caught:
        isolate.run(tmp_path, "analyze_handler", {}, wall_s=4)
    assert caught.value.code == "too_expensive"
    assert time.monotonic() - began < 10
    (tmp_path / "main.py").write_text(SEATS)
    assert isolate.run(tmp_path, "analyze_handler", {})["result"]["candidates"]


def test_a_public_server_limits_size_and_rate(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(http, "PUBLIC_CALLS_PER_MINUTE", 3)
    monkeypatch.setattr(http.time, "time", lambda: 1_800_000_000.0)

    async def go():
        async with _App(_public(tmp_path)) as app:
            big = [{"path": "main.py", "content": "#" * 300_000}]
            assert (await _call(app, "analyze_handler", files=big))["code"] == "limit_exceeded"
            codes = [(await app.rpc("tools/list", token=None)).status_code for _ in range(3)]
            assert codes == [200, 200, 429]
            assert (await app.client.get("/healthz")).status_code == 200

    asyncio.run(go())


def test_being_open_to_everyone_is_never_a_default(tmp_path: Path):
    for settings in (
        MCPSettings(transport="http", host="0.0.0.0", project_root=tmp_path),
        MCPSettings(transport="http", host="0.0.0.0", project_root=tmp_path, allow_anonymous=True),
    ):
        with pytest.raises(ConfigError):
            settings.validate()
