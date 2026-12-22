from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Event, Ticket


async def tickets_left(session: AsyncSession, event_id: int) -> int | None:
    return await session.scalar(select(Event.tickets_left).where(Event.id == event_id))


async def issue_ticket(session: AsyncSession, event_id: int) -> None:
    await session.execute(
        update(Event).where(Event.id == event_id).values(tickets_left=Event.tickets_left - 1)
    )
    session.add(Ticket(event_id=event_id))
