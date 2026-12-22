from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Item, Reservation


async def find(session: AsyncSession, item_id: int) -> Item | None:
    return await session.get(Item, item_id)


async def reserve(session: AsyncSession, item_id: int, qty: int) -> bool:
    result = await session.execute(
        update(Item)
        .where(Item.id == item_id, Item.available >= qty)
        .values(available=Item.available - qty)
    )
    if result.rowcount == 0:
        return False
    session.add(Reservation(item_id=item_id, qty=qty))
    return True
