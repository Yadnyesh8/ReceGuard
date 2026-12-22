from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import Conflict, NotFound
from app.repositories import events


async def sell_ticket(session: AsyncSession, event_id: int) -> None:
    left = await events.tickets_left(session, event_id)
    if left is None:
        raise NotFound("no such event")
    if left < 1:
        raise Conflict("sold out")
    await events.issue_ticket(session, event_id)
    await session.commit()
