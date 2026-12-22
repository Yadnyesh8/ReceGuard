import asyncio
import hmac
import os

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import (
    ApiKey,
    ApiKeyUse,
    Auction,
    Bid,
    Booking,
    Coupon,
    CouponRedemption,
    GiftCard,
    GiftCardClaim,
    Order,
    OtpAttempt,
    OtpChallenge,
    Product,
    ReferralReward,
    Referrer,
    Review,
    ReviewLike,
    Seat,
    Transfer,
    User,
    Wallet,
    Withdrawal,
)
from app.seed import SLOT_DIR

router = APIRouter(prefix="/v1")
WIDEN_SECONDS = float(os.environ.get("RACEBENCH_WIDEN_MS", "0")) / 1000
CACHE: dict[str, int] = {}


async def widen() -> None:
    if WIDEN_SECONDS:
        await asyncio.sleep(WIDEN_SECONDS)


class PurchaseIn(BaseModel):
    product_id: int
    qty: int = 1


class WithdrawIn(BaseModel):
    wallet_id: int
    amount: int


class TransferIn(BaseModel):
    from_id: int
    to_id: int
    amount: int


class CouponIn(BaseModel):
    code: str
    user_id: int


class ClaimIn(BaseModel):
    card_id: int
    amount: int


class SeatIn(BaseModel):
    seat_id: int
    user_id: int


class LikeIn(BaseModel):
    review_id: int
    user_id: int


class OtpIn(BaseModel):
    challenge_id: int
    code: str


class RegisterIn(BaseModel):
    email: str


class ApiKeyIn(BaseModel):
    key: str


class BidIn(BaseModel):
    auction_id: int
    user_id: int
    amount: int


class ReferralIn(BaseModel):
    referrer_id: int
    referee: str


class CounterIn(BaseModel):
    key: str


class SlotIn(BaseModel):
    slot_id: int
    claimant: str


@router.post("/inventory/purchase")
async def purchase(body: PurchaseIn, session: AsyncSession = Depends(get_session)):
    product = await session.get(Product, body.product_id)
    if product is None:
        raise HTTPException(404, "product not found")
    if product.stock < body.qty:
        raise HTTPException(409, "out of stock")
    await widen()
    product.stock = product.stock - body.qty
    session.add(Order(product_id=product.id, qty=body.qty))
    await session.commit()
    return {"stock": product.stock}


@router.post("/wallet/withdraw")
async def withdraw(body: WithdrawIn, session: AsyncSession = Depends(get_session)):
    wallet = await session.get(Wallet, body.wallet_id)
    if wallet is None:
        raise HTTPException(404, "wallet not found")
    if wallet.balance < body.amount:
        raise HTTPException(409, "insufficient balance")
    await widen()
    wallet.balance = wallet.balance - body.amount
    session.add(Withdrawal(wallet_id=wallet.id, amount=body.amount))
    await session.commit()
    return {"balance": wallet.balance}


@router.post("/wallet/transfer")
async def transfer(body: TransferIn, session: AsyncSession = Depends(get_session)):
    sender = await session.get(Wallet, body.from_id)
    receiver = await session.get(Wallet, body.to_id)
    if sender is None or receiver is None:
        raise HTTPException(404, "wallet not found")
    if sender.balance < body.amount:
        raise HTTPException(409, "insufficient balance")
    await widen()
    sender.balance = sender.balance - body.amount
    receiver.balance = receiver.balance + body.amount
    session.add(Transfer(from_id=sender.id, to_id=receiver.id, amount=body.amount))
    await session.commit()
    return {"sender_balance": sender.balance, "receiver_balance": receiver.balance}


@router.post("/coupons/redeem")
async def redeem_coupon(body: CouponIn, session: AsyncSession = Depends(get_session)):
    coupon = await session.scalar(select(Coupon).where(Coupon.code == body.code))
    if coupon is None:
        raise HTTPException(404, "unknown coupon")
    if coupon.used:
        raise HTTPException(409, "coupon already used")
    await widen()
    coupon.used = True
    session.add(CouponRedemption(coupon_id=coupon.id, user_id=body.user_id))
    await session.commit()
    return {"redeemed": coupon.code}


@router.post("/giftcards/claim")
async def claim_gift_card(body: ClaimIn, session: AsyncSession = Depends(get_session)):
    card = await session.get(GiftCard, body.card_id)
    if card is None:
        raise HTTPException(404, "gift card not found")
    if card.remaining < body.amount:
        raise HTTPException(409, "insufficient gift card balance")
    await widen()
    card.remaining = card.remaining - body.amount
    session.add(GiftCardClaim(card_id=card.id, amount=body.amount))
    await session.commit()
    return {"remaining": card.remaining}


@router.post("/seats/book")
async def book_seat(body: SeatIn, session: AsyncSession = Depends(get_session)):
    seat = await session.get(Seat, body.seat_id)
    if seat is None:
        raise HTTPException(404, "seat not found")
    if seat.booked_by is not None:
        raise HTTPException(409, "seat already booked")
    await widen()
    seat.booked_by = body.user_id
    session.add(Booking(seat_id=seat.id, user_id=body.user_id))
    await session.commit()
    return {"seat_id": seat.id, "booked_by": body.user_id}


@router.post("/reviews/like")
async def like_review(body: LikeIn, session: AsyncSession = Depends(get_session)):
    review = await session.get(Review, body.review_id)
    if review is None:
        raise HTTPException(404, "review not found")
    existing = await session.scalar(
        select(ReviewLike).where(
            ReviewLike.review_id == body.review_id, ReviewLike.user_id == body.user_id
        )
    )
    if existing is not None:
        raise HTTPException(409, "already liked")
    await widen()
    session.add(ReviewLike(review_id=review.id, user_id=body.user_id))
    review.like_count = review.like_count + 1
    await session.commit()
    return {"like_count": review.like_count}


@router.post("/auth/otp-verify")
async def verify_otp(body: OtpIn, session: AsyncSession = Depends(get_session)):
    challenge = await session.get(OtpChallenge, body.challenge_id)
    if challenge is None:
        raise HTTPException(404, "challenge not found")
    if challenge.attempts >= 3:
        raise HTTPException(429, "too many attempts")
    await widen()
    challenge.attempts = challenge.attempts + 1
    ok = hmac.compare_digest(challenge.code, body.code)
    session.add(OtpAttempt(challenge_id=challenge.id, success=ok))
    await session.commit()
    if not ok:
        raise HTTPException(401, "wrong code")
    return {"verified": True}


@router.post("/users/register")
async def register(body: RegisterIn, session: AsyncSession = Depends(get_session)):
    existing = await session.scalar(select(User).where(User.email == body.email))
    if existing is not None:
        raise HTTPException(409, "email already registered")
    await widen()
    user = User(email=body.email)
    session.add(user)
    await session.commit()
    return {"id": user.id, "email": user.email}


@router.post("/api-keys/consume")
async def consume_api_key(body: ApiKeyIn, session: AsyncSession = Depends(get_session)):
    api_key = await session.scalar(select(ApiKey).where(ApiKey.key == body.key))
    if api_key is None:
        raise HTTPException(404, "unknown key")
    if api_key.used_count >= api_key.limit:
        raise HTTPException(429, "quota exhausted")
    await widen()
    api_key.used_count = api_key.used_count + 1
    session.add(ApiKeyUse(key_id=api_key.id))
    await session.commit()
    return {"used": api_key.used_count, "limit": api_key.limit}


@router.post("/auctions/bid")
async def place_bid(body: BidIn, session: AsyncSession = Depends(get_session)):
    auction = await session.get(Auction, body.auction_id)
    if auction is None:
        raise HTTPException(404, "auction not found")
    if body.amount <= auction.highest_bid:
        raise HTTPException(409, "bid too low")
    await widen()
    auction.highest_bid = body.amount
    auction.winner_id = body.user_id
    session.add(Bid(auction_id=auction.id, user_id=body.user_id, amount=body.amount))
    await session.commit()
    return {"highest_bid": auction.highest_bid}


@router.post("/referrals/claim")
async def claim_referral(body: ReferralIn, session: AsyncSession = Depends(get_session)):
    referrer = await session.get(Referrer, body.referrer_id)
    if referrer is None:
        raise HTTPException(404, "referrer not found")
    claimed = await session.scalar(
        select(func.count()).where(ReferralReward.referrer_id == referrer.id)
    )
    if claimed >= referrer.max_rewards:
        raise HTTPException(409, "referral limit reached")
    await widen()
    session.add(ReferralReward(referrer_id=referrer.id, referee=body.referee))
    referrer.credits = referrer.credits + 10
    await session.commit()
    return {"credits": referrer.credits}


@router.post("/cache/counter")
async def bump_counter(body: CounterIn):
    value = CACHE.get(body.key, 0)
    await asyncio.sleep(0)
    await widen()
    CACHE[body.key] = value + 1
    return {"key": body.key, "count": CACHE[body.key]}


@router.post("/files/claim-slot")
async def claim_slot(body: SlotIn):
    path = SLOT_DIR / f"{body.slot_id}.txt"
    if await asyncio.to_thread(path.exists):
        raise HTTPException(409, "slot already claimed")
    await widen()
    await asyncio.to_thread(path.write_text, body.claimant)
    return {"slot_id": body.slot_id, "claimant": body.claimant}
