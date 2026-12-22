from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import Conflict
from app.repositories import pages


async def save(session: AsyncSession, page_id: int, version: int, body: str) -> int:
    page = await pages.find(session, page_id)
    if page.version != version or not await pages.replace(session, page_id, version, body):
        raise Conflict("the page changed, reload it")
    await session.commit()
    return version + 1
