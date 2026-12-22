from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import Conflict
from app.repositories import products


async def place(session: AsyncSession, lines: list[tuple[int, int]]) -> int:
    for product_id, qty in lines:
        if await products.stock(session, product_id) < qty:
            raise Conflict(f"product {product_id} is out of stock")
    for product_id, qty in lines:
        await products.take(session, product_id, qty)
    await session.commit()
    return len(lines)
