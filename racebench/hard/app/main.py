import asyncio
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import Base, Session, engine, get_session
from app.errors import Conflict, NotFound
from app.routers import catalog, money, workspace
from app.seed import reset
from app.services import webhooks


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with Session() as session:
        await reset(session)
    warm = await asyncio.gather(*(engine.connect() for _ in range(20)))
    await asyncio.gather(*(conn.close() for conn in warm))
    yield
    await engine.dispose()


app = FastAPI(title="shop", lifespan=lifespan)
app.include_router(catalog.router)
app.include_router(money.router)
app.include_router(workspace.router)


@app.exception_handler(Conflict)
async def conflict(request: Request, exc: Conflict):
    return JSONResponse({"detail": str(exc)}, status_code=409)


@app.exception_handler(NotFound)
async def not_found(request: Request, exc: NotFound):
    return JSONResponse({"detail": str(exc)}, status_code=404)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/admin/reset")
async def admin_reset(session: AsyncSession = Depends(get_session)):
    await reset(session)
    webhooks.forget_all()
    return {"status": "reset"}
