"""The website's accounts and the MCP access they grant. No Docker, no network."""

from __future__ import annotations

import html
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "web"))

import server  # noqa: E402

USER = {"email": "dev@example.com", "password": "correct horse battery"}


@pytest.fixture
def client(tmp_path: Path):
    app = server.create_app(tmp_path / "site.db")
    with TestClient(app, base_url="http://127.0.0.1:8000") as test_client:
        yield test_client


def call(client: TestClient, token: str | None, tool: str = "analyze_handler", **arguments):
    headers = {"accept": "application/json, text/event-stream"}
    if token:
        headers["authorization"] = f"Bearer {token}"
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    return client.post("/mcp", json=body, headers=headers)


def test_registering_gives_a_token_that_works_on_mcp(client):
    created = client.post("/api/register", json=USER)
    assert created.status_code == 201
    response = call(client, created.json()["token"])
    assert response.status_code == 200
    assert "45c7c4782e8a" in response.text  # the oversell finding in examples/shop


def test_mcp_refuses_missing_and_unknown_tokens(client):
    assert call(client, None).status_code == 401
    assert call(client, "rg_nope").status_code == 401


def test_a_new_token_revokes_the_old_one(client):
    old = client.post("/api/register", json=USER).json()["token"]
    new = client.post("/api/token", json={}).json()["token"]
    assert call(client, old).status_code == 401
    assert call(client, new).status_code == 200


def test_hosted_tokens_cannot_verify_or_leave_the_example(client):
    token = client.post("/api/register", json=USER).json()["token"]
    assert "disabled" in call(client, token, "verify_handler", target_id="purchase").text
    assert "outside the project root" in call(client, token, path="/etc").text


def test_simultaneous_signups_create_one_account(tmp_path):
    accounts = server.Accounts(tmp_path / "site.db")
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: accounts.register("a@b.co", "x" * 12), range(8)))
    assert sum(r is not None for r in results) == 1


def test_sign_in_and_out(client):
    client.post("/api/register", json=USER)
    assert client.get("/api/me").json()["email"] == USER["email"]
    client.post("/api/logout", json={})
    assert client.get("/api/me").json()["number"] is None
    assert client.post("/api/token", json={}).status_code == 401
    assert client.post("/api/login", json={**USER, "password": "wrong " * 3}).status_code == 401
    assert client.post("/api/login", json={**USER, "email": "Dev@Example.com"}).status_code == 200
    assert client.post("/api/register", json=USER).status_code == 409


@pytest.mark.parametrize(
    "body", [{}, {"email": "nope", "password": "x" * 12}, {"email": "a@b.co", "password": "short"}]
)
def test_bad_input_is_a_400(client, body):
    assert client.post("/api/register", json=body).status_code == 400


def test_cross_site_forms_and_floods_are_refused(client):
    assert client.post("/api/register", data=USER).status_code == 415
    codes = [client.post("/api/login", json=USER).status_code for _ in range(21)]
    assert codes[0] == 401 and codes[-1] == 429


def test_no_secret_is_stored_in_the_clear(client, tmp_path):
    token = client.post("/api/register", json=USER).json()["token"]
    stored = b"".join(p.read_bytes() for p in tmp_path.iterdir())
    assert USER["email"].encode() in stored
    for secret in (token, USER["password"], client.cookies[server.COOKIE]):
        assert secret.encode() not in stored


def test_the_page_quotes_what_was_recorded() -> None:
    """The numbers typed into the page must survive a new recording."""
    static = Path(__file__).parent.parent / "web" / "static"
    page = (static / "index.html").read_text()
    proof = json.loads((static / "proof.json").read_text())
    for side in ("before", "after"):
        twice = sum(r["sold"] > 1 for r in proof[side])
        assert f'data-fill="{side}">{twice} of {len(proof[side])}<' in page
    assert len(proof["verify"]) == 2
    for verdict in proof["verify"]:
        assert f"{verdict['violating_trials']} of {verdict['usable_trials']}" in page


def test_the_ai_page_quotes_what_was_recorded() -> None:
    web = Path(__file__).parent.parent / "web"
    page = (web / "static" / "ai.html").read_text()
    proof = json.loads((web / "static" / "proof.json").read_text())
    assert f"<em>{proof['tests']}</em>" in page
    amplified, plain = (f"{v['violating_trials']} of {v['usable_trials']}" for v in proof["verify"])
    assert f"Broken in {amplified} trials" in page and f"in {plain} without" in page
    assert f"Sold twice, {plain}<" in page
    oversell = next(f for f in proof["agent"]["scan"]["findings"] if f["route"] == "POST /orders")
    read, decide, write = (
        oversell[f"{s}_site"]["start_line"] for s in ("read", "decision", "write")
    )
    assert f"Read on line {read}, decision on line {decide}, write on line {write}" in page
    source = (web / "checkout_test.py").read_text().splitlines()
    for number, line in re.findall(r'<span data-n="(\d+)">(.*)</span>', page):
        assert source[int(number) - 1] == html.unescape(line)
