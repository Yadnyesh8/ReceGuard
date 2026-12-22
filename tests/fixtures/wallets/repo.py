import os

from sqlalchemy import ForeignKey, select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

engine = create_async_engine(
    os.environ["DATABASE_URL"].replace("postgresql://", "postgresql+asyncpg://"),
    pool_size=20,
)


class Base(DeclarativeBase):
    pass


class Wallet(Base):
    __tablename__ = "wallets"
    id: Mapped[int] = mapped_column(primary_key=True)
    balance: Mapped[int]


class Withdrawal(Base):
    __tablename__ = "withdrawals"
    id: Mapped[int] = mapped_column(primary_key=True)
    wallet_id: Mapped[int] = mapped_column(ForeignKey("wallets.id"))
    amount: Mapped[int]


async def get_session():
    async with AsyncSession(engine) as session:
        yield session


class WalletRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def balance(self, wallet_id: int) -> int:
        return await self.session.scalar(select(Wallet.balance).where(Wallet.id == wallet_id))

    async def save(self, wallet_id: int, balance: int, amount: int) -> None:
        await self.session.execute(
            update(Wallet).where(Wallet.id == wallet_id).values(balance=balance)
        )
        self.session.add(Withdrawal(wallet_id=wallet_id, amount=amount))
        await self.session.commit()
