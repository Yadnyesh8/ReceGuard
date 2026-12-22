from sqlalchemy import insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import SessionFactory, engine
from app.models import Base, Wallet

WALLET_IDS = range(1, 21)
STARTING_BALANCE = 100

# Arbitrary key for the advisory lock that serialises startup across processes.
_STARTUP_LOCK_KEY = 726_001


async def _insert_starting_data(session: AsyncSession) -> None:
    await session.execute(
        insert(Wallet),
        [{"id": i, "balance": STARTING_BALANCE} for i in WALLET_IDS],
    )


async def initialise_database() -> None:
    """Create missing tables, and the starting data if there are no wallets.

    Safe to run from several workers at once: the lock is held until commit.
    """
    async with engine.begin() as connection:
        await connection.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": _STARTUP_LOCK_KEY}
        )
        await connection.run_sync(Base.metadata.create_all)
        async with AsyncSession(bind=connection) as session:
            if await session.scalar(select(Wallet.id).limit(1)) is None:
                await _insert_starting_data(session)


async def reset_database() -> None:
    """Put the tables back to the starting data, atomically."""
    async with SessionFactory.begin() as session:
        # wallets is listed first so locks are taken in the same order as in a
        # withdrawal, which avoids deadlocking against one in flight.
        await session.execute(
            text("TRUNCATE TABLE wallets, withdrawals RESTART IDENTITY")
        )
        await _insert_starting_data(session)
