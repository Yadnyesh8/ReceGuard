from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import Conflict
from app.repositories import accounts


async def withdraw(session: AsyncSession, account_id: int, amount: int) -> int:
    balance = await accounts.balance(session, account_id)
    await accounts.lock(session, account_id)
    if balance < amount:
        raise Conflict("insufficient funds")
    await accounts.set_balance(session, account_id, balance - amount, amount)
    await session.commit()
    return balance - amount
