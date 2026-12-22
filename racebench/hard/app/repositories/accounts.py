from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Account, LedgerEntry


async def balance(session: AsyncSession, account_id: int) -> int:
    return await session.scalar(select(Account.balance).where(Account.id == account_id)) or 0


async def lock(session: AsyncSession, account_id: int) -> None:
    await session.execute(select(Account.id).where(Account.id == account_id).with_for_update())


async def set_balance(session: AsyncSession, account_id: int, balance: int, amount: int) -> None:
    await session.execute(update(Account).where(Account.id == account_id).values(balance=balance))
    session.add(LedgerEntry(account_id=account_id, amount=amount))
