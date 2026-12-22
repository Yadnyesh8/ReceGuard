import os

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

# READ COMMITTED is set explicitly: the withdrawal's conditional UPDATE relies on
# PostgreSQL re-checking its WHERE clause after waiting for a concurrent writer.
# Stricter levels would raise serialization errors instead.
engine = create_async_engine(
    os.environ["DATABASE_URL"],
    isolation_level="READ COMMITTED",
    pool_pre_ping=True,
)

SessionFactory = async_sessionmaker(engine, expire_on_commit=False)
