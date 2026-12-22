from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import engine, get_session
from app.models import Base, User
from app.schemas import SignupRequest, SignupResponse

# Arbitrary application-wide key for the schema creation lock.
SCHEMA_LOCK_KEY = 727_001

Session = Annotated[AsyncSession, Depends(get_session)]


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    async with engine.begin() as connection:
        # Serialises startup when several workers boot at once.
        await connection.execute(select(func.pg_advisory_xact_lock(SCHEMA_LOCK_KEY)))
        await connection.run_sync(Base.metadata.create_all)
        # The starting data is an empty users table, so there is nothing to seed.
    yield
    await engine.dispose()


app = FastAPI(lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post(
    "/signup",
    response_model=SignupResponse,
    responses={409: {"description": "Username is taken"}},
)
async def signup(request: SignupRequest, session: Session) -> SignupResponse:
    statement = (
        insert(User)
        .values(username=request.username, display_name=request.display_name)
        .on_conflict_do_nothing()
        .returning(User.id)
    )
    user_id = await session.scalar(statement)
    if user_id is None:
        raise HTTPException(status_code=409, detail="Username is taken")
    await session.commit()
    return SignupResponse(user_id=user_id)


@app.post("/admin/reset")
async def reset(session: Session) -> dict[str, str]:
    await session.execute(text("TRUNCATE TABLE users RESTART IDENTITY"))
    await session.commit()
    return {"status": "ok"}
