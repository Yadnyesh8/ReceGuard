from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Team, TeamMember


async def find(session: AsyncSession, team_id: int) -> Team:
    return await session.get_one(Team, team_id)


async def member_count(session: AsyncSession, team_id: int) -> int:
    members = select(func.count()).select_from(TeamMember).where(TeamMember.team_id == team_id)
    return await session.scalar(members)


async def add_member(session: AsyncSession, team_id: int, email: str) -> None:
    session.add(TeamMember(team_id=team_id, email=email))
    await session.flush()
