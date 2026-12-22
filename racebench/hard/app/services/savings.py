from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import Conflict
from app.repositories import savings


async def withdraw(session: AsyncSession, account_id: int, amount: int) -> int:
    account = await savings.open_for_change(session, account_id)
    if account.balance < amount:
        raise Conflict("insufficient funds")
    savings.debit(session, account, amount)
    await session.commit()
    return account.balance
