from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import Conflict
from app.repositories import documents


async def save(session: AsyncSession, document_id: int, version: int, body: str) -> int:
    document = await documents.find(session, document_id)
    if document.version != version:
        raise Conflict("the document changed, reload it")
    documents.store(session, document, body)
    await session.commit()
    return document.version
