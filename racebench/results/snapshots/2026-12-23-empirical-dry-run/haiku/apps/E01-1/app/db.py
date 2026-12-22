import os

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.models import Product

PRODUCT_COUNT = 20
INITIAL_STOCK = 5
DATABASE_URL_PREFIX = "postgresql+asyncpg://"


def create_engine_from_env() -> AsyncEngine:
    url = os.environ.get("DATABASE_URL", "")
    if not url.startswith(DATABASE_URL_PREFIX):
        raise RuntimeError(
            f"DATABASE_URL must be set and start with {DATABASE_URL_PREFIX!r}"
        )
    return create_async_engine(url, pool_pre_ping=True)


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def insert_starting_products(session: AsyncSession) -> None:
    rows = [
        {"id": product_id, "stock": INITIAL_STOCK}
        for product_id in range(1, PRODUCT_COUNT + 1)
    ]
    stmt = (
        pg_insert(Product)
        .values(rows)
        .on_conflict_do_nothing(index_elements=["id"])
    )
    await session.execute(stmt)


async def seed_if_empty(session: AsyncSession) -> None:
    count = await session.scalar(select(func.count()).select_from(Product))
    if not count:
        await insert_starting_products(session)


async def reset_to_starting_data(session: AsyncSession) -> None:
    # TRUNCATE takes an exclusive lock, so it waits for in-flight checkouts.
    await session.execute(text("TRUNCATE TABLE orders, products"))
    await insert_starting_products(session)
