from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CreditEntry


async def add(session: AsyncSession, account_id: int, amount: int) -> None:
    session.add(CreditEntry(account_id=account_id, amount=amount))
    await session.commit()
