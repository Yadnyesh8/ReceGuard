from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Page, PageRevision


async def find(session: AsyncSession, page_id: int) -> Page:
    return await session.get_one(Page, page_id)


async def replace(session: AsyncSession, page_id: int, version: int, body: str) -> bool:
    result = await session.execute(
        update(Page)
        .where(Page.id == page_id, Page.version == version)
        .values(body=body, version=version + 1)
    )
    if result.rowcount == 0:
        return False
    session.add(PageRevision(page_id=page_id, body=body))
    return True
