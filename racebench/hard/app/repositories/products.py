from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import OrderLine, Product


async def stock(session: AsyncSession, product_id: int) -> int:
    return await session.scalar(select(Product.stock).where(Product.id == product_id)) or 0


async def take(session: AsyncSession, product_id: int, qty: int) -> None:
    product = await session.get(Product, product_id)
    product.stock = product.stock - qty
    session.add(OrderLine(product_id=product_id, qty=qty))
