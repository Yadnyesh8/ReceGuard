from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import Conflict
from app.repositories import rooms


async def book(session: AsyncSession, room_id: int, guest: str) -> None:
    room = await rooms.lock(session, room_id)
    await rooms.count_view(session, room)
    if room.guest is not None:
        raise Conflict("room is taken")
    rooms.assign(session, room, guest)
    await session.commit()
