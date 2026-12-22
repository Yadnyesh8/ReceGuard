"""Import and wiring check, no database. Races are what `raceguard verify` is for."""

from __future__ import annotations

import httpx

from realworld.main import app

ROUTES = {
    ("POST", "/cards/transfer"),
    ("POST", "/offers/{offer_id}/accept"),
    ("POST", "/gift-codes/redeem"),
    ("POST", "/register"),
    ("POST", "/invites"),
    ("POST", "/stores/{store_id}/staff"),
    ("POST", "/promos/apply"),
    ("POST", "/definitions/{definition_id}/vote"),
    ("POST", "/players/{player_id}/activate-email"),
    ("POST", "/cards/transfer-locked"),
    ("POST", "/offers/{offer_id}/accept-once"),
    ("POST", "/handles"),
    ("GET", "/health"),
}


def test_every_route_is_registered() -> None:
    found = {(m.upper(), p) for p, methods in app.openapi()["paths"].items() for m in methods}
    assert ROUTES <= found, ROUTES - found


async def test_health() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/health")
    assert response.json() == {"status": "ok"}
