"""FastAPI application: health check, signup, and admin reset."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from sqlalchemy.exc import IntegrityError

from app import db
from app.config import load_database_url
from app.models import User
from app.schemas import SignupRequest, SignupResponse

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    engine = db.create_engine(load_database_url())
    session_factory = db.create_session_factory(engine)
    app.state.session_factory = session_factory
    try:
        await db.init_schema(engine)
        await db.seed_if_empty(session_factory)
        log.info("database schema and starting data ready")
        yield
    finally:
        await engine.dispose()


app = FastAPI(title="Community API", lifespan=lifespan)


def get_session_factory(request: Request) -> db.SessionFactory:
    return request.app.state.session_factory


SessionFactoryDep = Annotated[db.SessionFactory, Depends(get_session_factory)]


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/admin/reset")
async def admin_reset(session_factory: SessionFactoryDep) -> dict[str, str]:
    await db.reset_to_starting_data(session_factory)
    return {"status": "reset"}


@app.post("/signup", response_model=SignupResponse)
async def signup(
    body: SignupRequest, session_factory: SessionFactoryDep
) -> SignupResponse:
    user = User(username=body.username, display_name=body.display_name)
    try:
        async with session_factory.begin() as session:
            session.add(user)
            # The unique index on lower(username) is the source of truth, so a
            # concurrent signup for the same name also lands here.
            await session.flush()
    except IntegrityError:
        raise HTTPException(status_code=409, detail="Username is already taken")
    return SignupResponse(user_id=user.id)
