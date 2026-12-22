from sqlalchemy import insert, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.database import engine
from app.models import Base, Product

PRODUCT_IDS = range(1, 21)
INITIAL_STOCK = 5

# Arbitrary application-wide key for the startup advisory lock.
_STARTUP_LOCK_KEY = 7_201_001


async def _insert_starting_data(conn: AsyncConnection) -> None:
    await conn.execute(
        insert(Product),
        [{"id": product_id, "stock": INITIAL_STOCK} for product_id in PRODUCT_IDS],
    )


async def initialize_database() -> None:
    """Create missing tables, and the starting data if there are no products."""
    async with engine.begin() as conn:
        # Several workers may start at once. The lock is released on commit.
        await conn.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": _STARTUP_LOCK_KEY}
        )
        await conn.run_sync(Base.metadata.create_all)
        if await conn.scalar(select(Product.id).limit(1)) is None:
            await _insert_starting_data(conn)


async def reset_database() -> None:
    """Delete all orders and restore the starting data, atomically."""
    async with engine.begin() as conn:
        # products is listed first so that locks are taken in the same order as
        # in checkout, which avoids deadlocking with in-flight orders.
        await conn.execute(text("TRUNCATE TABLE products, orders RESTART IDENTITY"))
        await _insert_starting_data(conn)
