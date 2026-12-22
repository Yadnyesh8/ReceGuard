import os

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

DATABASE_URL = os.environ.get(
    "RACEBENCH_DATABASE_URL",
    "postgresql+asyncpg://racebench:racebench@localhost:55432/racebench",
)

engine = create_async_engine(DATABASE_URL, pool_size=30, max_overflow=10)
Session = async_sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


async def get_session():
    async with Session() as session:
        yield session
