import os

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

# The pool size is per process: workers * (pool_size + max_overflow) must stay
# below the server's max_connections.
engine = create_async_engine(
    os.environ["DATABASE_URL"],
    pool_size=10,
    max_overflow=10,
    pool_pre_ping=True,
    # Checkout relies on READ COMMITTED: a blocked UPDATE re-checks its WHERE
    # clause against the newly committed row instead of failing to serialize.
    isolation_level="READ COMMITTED",
)

SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
