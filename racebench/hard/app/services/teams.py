from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import Conflict
from app.repositories import teams


async def add_member(session: AsyncSession, team_id: int, email: str) -> None:
    team = await teams.find(session, team_id)
    if await teams.member_count(session, team_id) >= team.seats:
        raise Conflict("team is full")
    try:
        await teams.add_member(session, team_id, email)
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise Conflict("already a member") from None
