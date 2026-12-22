import asyncio

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import (
    Auction,
    Bid,
    Charge,
    Coupon,
    IdempotencyKey,
    Order,
    Product,
    SafeCouponRedemption,
    Wallet,
    Withdrawal,
)
from app.routers.vulnerable import BidIn, CounterIn, CouponIn, PurchaseIn, WithdrawIn

router = APIRouter(prefix="/v1/safe")
CACHE: dict[str, int] = {}
_counter_lock = asyncio.Lock()


class ChargeIn(BaseModel):
    wallet_id: int
    amount: int


@router.post("/inventory/purchase")
async def safe_purchase(body: PurchaseIn, session: AsyncSession = Depends(get_session)):
    stock = await session.scalar(
        update(Product)
        .where(Product.id == body.product_id, Product.stock >= body.qty)
        .values(stock=Product.stock - body.qty)
        .returning(Product.stock)
    )
    if stock is None:
        raise HTTPException(409, "out of stock")
    session.add(Order(product_id=body.product_id, qty=body.qty))
    await session.commit()
    return {"stock": stock}


@router.post("/wallet/withdraw")
async def safe_withdraw(body: WithdrawIn, session: AsyncSession = Depends(get_session)):
    wallet = await session.scalar(
        select(Wallet).where(Wallet.id == body.wallet_id).with_for_update()
    )
    if wallet is None:
        raise HTTPException(404, "wallet not found")
    if wallet.balance < body.amount:
        raise HTTPException(409, "insufficient balance")
    wallet.balance = wallet.balance - body.amount
    session.add(Withdrawal(wallet_id=wallet.id, amount=body.amount))
    await session.commit()
    return {"balance": wallet.balance}


@router.post("/coupons/redeem")
async def safe_redeem_coupon(body: CouponIn, session: AsyncSession = Depends(get_session)):
    coupon = await session.scalar(select(Coupon).where(Coupon.code == body.code))
    if coupon is None:
        raise HTTPException(404, "unknown coupon")
    session.add(SafeCouponRedemption(coupon_id=coupon.id, user_id=body.user_id))
    coupon.used = True
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "coupon already used") from None
    return {"redeemed": body.code}


@router.post("/auctions/bid")
async def safe_place_bid(body: BidIn, session: AsyncSession = Depends(get_session)):
    auction = await session.get(Auction, body.auction_id)
    if auction is None:
        raise HTTPException(404, "auction not found")
    result = await session.execute(
        update(Auction)
        .where(
            Auction.id == auction.id,
            Auction.version == auction.version,
            Auction.highest_bid < body.amount,
        )
        .values(
            highest_bid=body.amount, winner_id=body.user_id, version=Auction.version + 1
        )
    )
    if result.rowcount == 0:
        raise HTTPException(409, "bid too low or auction changed, retry")
    session.add(Bid(auction_id=auction.id, user_id=body.user_id, amount=body.amount))
    await session.commit()
    return {"highest_bid": body.amount}


@router.post("/payments/charge")
async def safe_charge(
    body: ChargeIn,
    idempotency_key: str = Header(),
    session: AsyncSession = Depends(get_session),
):
    session.add(IdempotencyKey(key=idempotency_key))
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "duplicate request") from None
    balance = await session.scalar(
        update(Wallet)
        .where(Wallet.id == body.wallet_id, Wallet.balance >= body.amount)
        .values(balance=Wallet.balance - body.amount)
        .returning(Wallet.balance)
    )
    if balance is None:
        raise HTTPException(409, "insufficient balance")
    session.add(
        Charge(wallet_id=body.wallet_id, amount=body.amount, idempotency_key=idempotency_key)
    )
    await session.commit()
    return {"balance": balance}


@router.post("/cache/counter")
async def safe_bump_counter(body: CounterIn):
    async with _counter_lock:
        value = CACHE.get(body.key, 0)
        await asyncio.sleep(0)
        CACHE[body.key] = value + 1
        return {"key": body.key, "count": CACHE[body.key]}
