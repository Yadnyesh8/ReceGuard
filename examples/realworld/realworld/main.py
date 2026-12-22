"""Endpoints rebuilt from public race-condition reports.

Nine vulnerable handlers, one per report, and three written correctly. None
of this code was used to develop the scanner; see examples/realworld/README.md.
"""

from __future__ import annotations

from fastapi import FastAPI

from realworld.routes import (
    cards,
    correct,
    giftcodes,
    invites,
    offers,
    players,
    promos,
    registrations,
    staff,
    votes,
)


def create_app() -> FastAPI:
    app = FastAPI(title="RaceGuard real-world cases", version="0.1.0")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    for module in (
        cards,
        offers,
        giftcodes,
        registrations,
        invites,
        staff,
        promos,
        votes,
        players,
        correct,
    ):
        app.include_router(module.router)
    return app


app = create_app()
