from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Payment, Refund


async def amount(session: AsyncSession, payment_id: int) -> int:
    return await session.scalar(select(Payment.amount).where(Payment.id == payment_id)) or 0


async def total_refunded(session: AsyncSession, payment_id: int) -> int:
    total = select(func.coalesce(func.sum(Refund.amount), 0))
    return await session.scalar(total.where(Refund.payment_id == payment_id))


def add_refund(session: AsyncSession, payment_id: int, amount: int) -> None:
    session.add(Refund(payment_id=payment_id, amount=amount))
