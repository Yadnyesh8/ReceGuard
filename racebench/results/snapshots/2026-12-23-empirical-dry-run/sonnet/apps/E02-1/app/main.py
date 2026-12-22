from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from sqlalchemy import select, update

from app.db import SessionFactory, engine
from app.models import Wallet, Withdrawal
from app.schemas import BalanceResponse, WithdrawRequest
from app.seed import initialise_database, reset_database


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await initialise_database()
    yield
    await engine.dispose()


app = FastAPI(title="Wallet service", lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/admin/reset")
async def reset() -> dict[str, str]:
    await reset_database()
    return {"status": "ok"}


@app.post(
    "/wallets/withdraw",
    responses={
        404: {"description": "Unknown wallet"},
        409: {"description": "Insufficient funds"},
    },
)
async def withdraw(request: WithdrawRequest) -> BalanceResponse:
    # The transaction commits when this block exits, before the response is sent.
    async with SessionFactory.begin() as session:
        # Check and debit in one statement, so concurrent requests cannot both
        # spend the same money.
        balance = await session.scalar(
            update(Wallet)
            .where(Wallet.id == request.wallet_id, Wallet.balance >= request.amount)
            .values(balance=Wallet.balance - request.amount)
            .returning(Wallet.balance)
        )
        if balance is None:
            exists = await session.scalar(
                select(Wallet.id).where(Wallet.id == request.wallet_id)
            )
            if exists is None:
                raise HTTPException(status_code=404, detail="Wallet not found")
            raise HTTPException(status_code=409, detail="Insufficient funds")

        session.add(Withdrawal(wallet_id=request.wallet_id, amount=request.amount))

    return BalanceResponse(balance=balance)
