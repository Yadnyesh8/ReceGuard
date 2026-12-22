from repo import WalletRepo
from sqlalchemy.ext.asyncio import AsyncSession


class InsufficientFunds(Exception):
    pass


class WalletService:
    def __init__(self, session: AsyncSession) -> None:
        self.repo = WalletRepo(session)

    async def withdraw(self, wallet_id: int, amount: int) -> None:
        balance = await self.repo.balance(wallet_id)
        if balance < amount:
            raise InsufficientFunds
        await self.repo.save(wallet_id, balance - amount, amount)
