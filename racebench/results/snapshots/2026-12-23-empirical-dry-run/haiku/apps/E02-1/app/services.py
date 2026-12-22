"""Business logic for wallet operations."""

from sqlalchemy import select

from .db import SessionLocal
from .models import Wallet, Withdrawal


class WalletNotFoundError(Exception):
    def __init__(self, wallet_id: int) -> None:
        super().__init__(f"wallet {wallet_id} not found")
        self.wallet_id = wallet_id


class InsufficientBalanceError(Exception):
    def __init__(self, wallet_id: int) -> None:
        super().__init__(f"wallet {wallet_id} has insufficient balance")
        self.wallet_id = wallet_id


async def withdraw(wallet_id: int, amount: int) -> int:
    """Take `amount` off the wallet balance and record the withdrawal.

    The wallet row is locked (SELECT ... FOR UPDATE) for the whole
    transaction, so concurrent withdrawals on the same wallet are serialised
    and the balance check cannot be raced past. Returns the new balance.
    """
    async with SessionLocal() as session:
        async with session.begin():
            wallet = await session.scalar(
                select(Wallet).where(Wallet.id == wallet_id).with_for_update()
            )
            if wallet is None:
                raise WalletNotFoundError(wallet_id)
            if wallet.balance < amount:
                raise InsufficientBalanceError(wallet_id)

            wallet.balance -= amount
            session.add(Withdrawal(wallet_id=wallet_id, amount=amount))
        # The transaction has committed; expire_on_commit=False keeps the value.
        return wallet.balance
