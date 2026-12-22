import asyncio
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import Base, Session, engine, get_session
from app.routers import safe, vulnerable
from app.seed import reset


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with Session() as session:
        await reset(session)
    # Open the pool up front, as a production pool would be, so the first
    # burst measures the handlers rather than connection setup.
    warm = await asyncio.gather(*(engine.connect() for _ in range(20)))
    await asyncio.gather(*(conn.close() for conn in warm))
    yield
    await engine.dispose()


app = FastAPI(title="racebench", lifespan=lifespan)
app.include_router(vulnerable.router)
app.include_router(safe.router)


@app.get("/health")
async def health():
    return {"status": "ok", "widen_ms": vulnerable.WIDEN_SECONDS * 1000}


@app.post("/admin/reset")
async def admin_reset(session: AsyncSession = Depends(get_session)):
    await reset(session)
    vulnerable.CACHE.clear()
    safe.CACHE.clear()
    return {"status": "reset"}


@app.get("/admin/state")
async def admin_state():
    return {
        "cache_counter": sum(vulnerable.CACHE.values()),
        "safe_cache_counter": sum(safe.CACHE.values()),
    }
