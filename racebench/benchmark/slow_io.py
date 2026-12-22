"""The app with every database, file and sleep call taking SLOW_IO_MS longer.

A busy database does the same to production. The delay goes everywhere alike, so
this judges a patch without knowing where any tool thinks the race is.
"""

import asyncio
import functools
import os

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

DELAY = float(os.environ.get("SLOW_IO_MS", "20")) / 1000
_sleep = asyncio.sleep


def slowed(call):
    @functools.wraps(call)
    async def wrapper(*args, **kwargs):
        result = await call(*args, **kwargs)
        await _sleep(DELAY)
        return result

    return wrapper


for name in ("execute", "scalar", "scalars", "get", "refresh", "flush", "commit"):
    setattr(AsyncSession, name, slowed(getattr(AsyncSession, name)))
for name in ("execute", "scalar", "scalars", "commit"):
    setattr(AsyncConnection, name, slowed(getattr(AsyncConnection, name)))
asyncio.to_thread = slowed(asyncio.to_thread)
asyncio.sleep = lambda delay, *rest: _sleep(delay or DELAY, *rest)

from app.main import app  # noqa: E402, F401
