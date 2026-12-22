from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel
from repo import Base, Wallet, engine, get_session
from service import InsufficientFunds, WalletService
from sqlalchemy.ext.asyncio import AsyncSession

app = FastAPI()


class Withdrawal(BaseModel):
    wallet_id: int
    amount: int


@app.get("/health")
async def health():
    return {}


@app.post("/admin/reset")
async def reset():
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    async with AsyncSession(engine) as session:
        session.add_all(Wallet(id=i, balance=100) for i in range(1, 31))
        await session.commit()
    return {}


@app.post("/wallets/withdraw")
async def withdraw(body: Withdrawal, session: AsyncSession = Depends(get_session)):
    service = WalletService(session)
    try:
        await service.withdraw(body.wallet_id, body.amount)
    except InsufficientFunds:
        raise HTTPException(409, "insufficient funds") from None
    return {"withdrawn": body.amount}
