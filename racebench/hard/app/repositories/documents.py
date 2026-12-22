from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Document, DocumentRevision


async def find(session: AsyncSession, document_id: int) -> Document:
    return await session.get_one(Document, document_id)


def store(session: AsyncSession, document: Document, body: str) -> None:
    document.body = body
    document.version = document.version + 1
    session.add(DocumentRevision(document_id=document.id, body=body))
