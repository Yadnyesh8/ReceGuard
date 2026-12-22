"""Engine, session factory, schema creation, seeding and reset."""

import os

from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, async_sessionmaker, create_async_engine

from .models import Base, Wallet

NUM_WALLETS = 20
STARTING_BALANCE = 100

# Arbitrary key for a Postgres advisory lock. It serialises schema creation,
# seeding and reset when several workers start or reset at the same time.
_STARTUP_LOCK_KEY = 728_311_004

_ASYNCPG_PREFIX = "postgresql+asyncpg://"


def _database_url() -> str:
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    if not url.startswith(_ASYNCPG_PREFIX):
        raise RuntimeError(f"DATABASE_URL must start with {_ASYNCPG_PREFIX}")
    return url


engine = create_async_engine(_database_url(), pool_pre_ping=True)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def _lock(conn: AsyncConnection) -> None:
    await conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _STARTUP_LOCK_KEY})


async def _insert_starting_wallets(conn: AsyncConnection) -> None:
    rows = [{"id": i, "balance": STARTING_BALANCE} for i in range(1, NUM_WALLETS + 1)]
    await conn.execute(insert(Wallet.__table__), rows)


async def init_db() -> None:
    """Create the tables, and the starting data if the wallets table is empty."""
    async with engine.begin() as conn:
        await _lock(conn)
        await conn.run_sync(Base.metadata.create_all)
        count = await conn.scalar(select(func.count()).select_from(Wallet.__table__))
        if count == 0:
            await _insert_starting_wallets(conn)


async def reset_db() -> None:
    """Put the tables back to the starting data."""
    async with engine.begin() as conn:
        await _lock(conn)
        await conn.execute(text("TRUNCATE withdrawals, wallets RESTART IDENTITY"))
        await _insert_starting_wallets(conn)


async def dispose_engine() -> None:
    await engine.dispose()
