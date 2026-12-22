from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import Conflict
from app.repositories import payments


async def refund(session: AsyncSession, payment_id: int, amount: int) -> None:
    async with session.begin():
        paid = await payments.amount(session, payment_id)
        refunded = await payments.total_refunded(session, payment_id)
        if refunded + amount > paid:
            raise Conflict("refund exceeds the payment")
        payments.add_refund(session, payment_id, amount)
