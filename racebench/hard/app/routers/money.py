from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.services import accounts, payments, payouts, savings, webhooks

router = APIRouter()


class WithdrawIn(BaseModel):
    account_id: int
    amount: int


class RefundIn(BaseModel):
    payment_id: int
    amount: int


class PayoutIn(BaseModel):
    payout_id: int


class PaymentEvent(BaseModel):
    event_id: str
    account_id: int
    amount: int


@router.post("/accounts/withdraw")
async def withdraw_cash(body: WithdrawIn, session: AsyncSession = Depends(get_session)):
    return {"balance": await accounts.withdraw(session, body.account_id, body.amount)}


@router.post("/savings/withdraw")
async def withdraw_savings(body: WithdrawIn, session: AsyncSession = Depends(get_session)):
    return {"balance": await savings.withdraw(session, body.account_id, body.amount)}


@router.post("/payments/refund")
async def refund_payment(body: RefundIn, session: AsyncSession = Depends(get_session)):
    await payments.refund(session, body.payment_id, body.amount)
    return {"refunded": body.amount}


@router.post("/payouts/approve")
async def approve_payout(body: PayoutIn, session: AsyncSession = Depends(get_session)):
    await payouts.approve(session, body.payout_id)
    return {"status": "paid"}


@router.post("/webhooks/payment")
async def payment_webhook(body: PaymentEvent, session: AsyncSession = Depends(get_session)):
    fresh = await webhooks.receive(session, body.event_id, body.account_id, body.amount)
    return {"status": "processed" if fresh else "duplicate"}
