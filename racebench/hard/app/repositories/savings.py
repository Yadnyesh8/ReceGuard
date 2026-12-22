from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import SavingsAccount, SavingsWithdrawal


async def open_for_change(session: AsyncSession, account_id: int) -> SavingsAccount:
    statement = select(SavingsAccount).where(SavingsAccount.id == account_id).with_for_update()
    return (await session.execute(statement)).scalar_one()


def debit(session: AsyncSession, account: SavingsAccount, amount: int) -> None:
    account.balance = account.balance - amount
    session.add(SavingsWithdrawal(account_id=account.id, amount=amount))
