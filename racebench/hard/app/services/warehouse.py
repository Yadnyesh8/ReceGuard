from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import Conflict, NotFound
from app.repositories import items


async def reserve(session: AsyncSession, item_id: int, qty: int) -> None:
    item = await items.find(session, item_id)
    if item is None:
        raise NotFound("no such item")
    if item.available < qty:
        raise Conflict(f"only {item.available} left")
    if not await items.reserve(session, item_id, qty):
        raise Conflict("just sold out")
    await session.commit()
