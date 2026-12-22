from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Room, RoomBooking


async def lock(session: AsyncSession, room_id: int) -> Room:
    result = await session.execute(select(Room).where(Room.id == room_id).with_for_update())
    return result.scalar_one()


async def count_view(session: AsyncSession, room: Room) -> None:
    room.views = room.views + 1
    await session.commit()


def assign(session: AsyncSession, room: Room, guest: str) -> None:
    room.guest = guest
    session.add(RoomBooking(room_id=room.id, guest=guest))
