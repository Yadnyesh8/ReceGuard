from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import Conflict
from app.repositories import payouts


async def approve(session: AsyncSession, payout_id: int) -> None:
    payout = await payouts.find(session, payout_id)
    if not payout.is_open:
        raise Conflict("payout is already paid")
    payouts.pay(session, payout)
    await session.commit()
