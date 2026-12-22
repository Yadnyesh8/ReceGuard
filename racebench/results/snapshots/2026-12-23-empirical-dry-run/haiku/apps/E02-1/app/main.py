from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, status
from pydantic import BaseModel, Field

from .db import dispose_engine, init_db, reset_db
from .services import InsufficientBalanceError, WalletNotFoundError, withdraw


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    await init_db()
    try:
        yield
    finally:
        await dispose_engine()


app = FastAPI(title="Wallet service", lifespan=lifespan)


class WithdrawRequest(BaseModel):
    wallet_id: int
    amount: int = Field(gt=0)


class BalanceResponse(BaseModel):
    balance: int


class StatusResponse(BaseModel):
    status: str


@app.get("/health", status_code=status.HTTP_200_OK)
async def health() -> StatusResponse:
    return StatusResponse(status="ok")


@app.post("/wallets/withdraw", status_code=status.HTTP_200_OK)
async def withdraw_from_wallet(body: WithdrawRequest) -> BalanceResponse:
    try:
        balance = await withdraw(body.wallet_id, body.amount)
    except WalletNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Wallet not found")
    except InsufficientBalanceError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Insufficient balance"
        )
    return BalanceResponse(balance=balance)


@app.post("/admin/reset", status_code=status.HTTP_200_OK)
async def admin_reset() -> StatusResponse:
    await reset_db()
    return StatusResponse(status="ok")
