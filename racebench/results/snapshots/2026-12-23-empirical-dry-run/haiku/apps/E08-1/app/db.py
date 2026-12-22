"""Database engine, schema creation, and starting data."""

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.models import Base, User

# Rows inserted whenever the users table is empty (on startup and on reset).
STARTING_USERS: list[dict[str, str]] = []

# Advisory lock key so several app instances starting at once do not race on
# CREATE TABLE or on the starting-data insert.
_STARTUP_LOCK_KEY = 0x5EED0001

SessionFactory = async_sessionmaker[AsyncSession]


def create_engine(database_url: str) -> AsyncEngine:
    return create_async_engine(database_url, pool_pre_ping=True)


def create_session_factory(engine: AsyncEngine) -> SessionFactory:
    return async_sessionmaker(engine, expire_on_commit=False)


async def _take_lock(session: AsyncSession) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"), {"key": _STARTUP_LOCK_KEY}
    )


def _insert_starting_data(session: AsyncSession) -> None:
    session.add_all([User(**row) for row in STARTING_USERS])


async def init_schema(engine: AsyncEngine) -> None:
    """Create any missing tables and indexes."""
    async with engine.begin() as conn:
        await conn.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": _STARTUP_LOCK_KEY}
        )
        await conn.run_sync(Base.metadata.create_all)


async def seed_if_empty(session_factory: SessionFactory) -> None:
    """Insert the starting data, but only if the users table is empty."""
    async with session_factory.begin() as session:
        await _take_lock(session)
        count = await session.scalar(select(func.count()).select_from(User))
        if not count:
            _insert_starting_data(session)


async def reset_to_starting_data(session_factory: SessionFactory) -> None:
    """Remove all users, reset id sequences, and re-insert the starting data."""
    async with session_factory.begin() as session:
        await _take_lock(session)
        await session.execute(
            text(f"TRUNCATE TABLE {User.__tablename__} RESTART IDENTITY")
        )
        _insert_starting_data(session)
