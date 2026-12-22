"""Correctly written versions, as each report's fix describes them. They
exist to measure false positives on code the scanner has never seen.

- the Starbucks transfer with the pessimistic lock its author suggested,
  taken in primary key order
- the Stripe offer accepted with one conditional UPDATE
- a registration that leans on a unique constraint, as the web2py
  maintainer advised
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from realworld.db import get_session
from realworld.models import FeeCredit, FeeOffer, GiftCard, Handle

router = APIRouter()


class LockedTransfer(BaseModel):
    from_card: int
    to_card: int
    amount: int


@router.post("/cards/transfer-locked")
async def transfer_locked(body: LockedTransfer, session: AsyncSession = Depends(get_session)):
    rows = (
        await session.execute(
            select(GiftCard)
            .where(GiftCard.id.in_([body.from_card, body.to_card]))
            .order_by(GiftCard.id)
            .with_for_update()
        )
    ).scalars().all()
    cards = {card.id: card for card in rows}
    if body.from_card not in cards or body.to_card not in cards:
        raise HTTPException(status_code=404, detail="card not found")
    if cards[body.from_card].balance < body.amount:
        raise HTTPException(status_code=400, detail="not enough on the card")
    cards[body.from_card].balance -= body.amount
    cards[body.to_card].balance += body.amount
    await session.commit()
    return {"ok": True}


@router.post("/offers/{offer_id}/accept-once")
async def accept_offer_once(offer_id: int, session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        update(FeeOffer)
        .where(FeeOffer.id == offer_id, FeeOffer.accepted.is_(False))
        .values(accepted=True)
        .returning(FeeOffer.volume)
    )
    volume = result.scalar_one_or_none()
    if volume is None:
        raise HTTPException(status_code=409, detail="offer already accepted")
    session.add(FeeCredit(offer_id=offer_id, volume=volume))
    await session.commit()
    return {"fee_free_volume": volume}


class ClaimHandle(BaseModel):
    name: str


@router.post("/handles")
async def claim_handle(body: ClaimHandle, session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        insert(Handle).values(name=body.name).on_conflict_do_nothing().returning(Handle.id)
    )
    handle_id = result.scalar_one_or_none()
    if handle_id is None:
        raise HTTPException(status_code=409, detail="handle taken")
    await session.commit()
    return {"id": handle_id}
