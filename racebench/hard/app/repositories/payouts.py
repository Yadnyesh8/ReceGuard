from sqlalchemy.ext.asyncio import AsyncSession

from app.models import BankTransfer, Payout


async def find(session: AsyncSession, payout_id: int) -> Payout:
    return await session.get_one(Payout, payout_id)


def pay(session: AsyncSession, payout: Payout) -> None:
    payout.status = "paid"
    session.add(BankTransfer(payout_id=payout.id, amount=payout.amount))
