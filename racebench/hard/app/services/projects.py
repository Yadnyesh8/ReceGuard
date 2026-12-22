from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import Conflict
from app.repositories import projects


async def add_member(session: AsyncSession, project_id: int, email: str) -> None:
    project = await projects.lock(session, project_id)
    if await projects.member_count(session, project_id) >= project.max_members:
        raise Conflict("project is full")
    try:
        await projects.add_member(session, project_id, email)
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise Conflict("already a member") from None
