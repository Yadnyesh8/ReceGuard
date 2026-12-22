import asyncio
from collections import defaultdict
from contextlib import asynccontextmanager

_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


@asynccontextmanager
async def hold(key: str):
    async with _locks[key]:
        yield
