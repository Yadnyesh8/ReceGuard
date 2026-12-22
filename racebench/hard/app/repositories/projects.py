from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Project, ProjectMember


async def lock(session: AsyncSession, project_id: int) -> Project:
    return await session.get_one(Project, project_id, with_for_update=True)


async def member_count(session: AsyncSession, project_id: int) -> int:
    members = select(func.count()).select_from(ProjectMember)
    return await session.scalar(members.where(ProjectMember.project_id == project_id))


async def add_member(session: AsyncSession, project_id: int, email: str) -> None:
    session.add(ProjectMember(project_id=project_id, email=email))
    await session.flush()
