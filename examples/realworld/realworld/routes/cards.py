"""Rebuilt from: "Hacking Starbucks for unlimited coffee", Egor Homakov,
sakurity.com, 21 May 2015.

Balance moves between two gift cards. The report's confirm step checked the
source card's balance, then debited and credited. Two confirms sent at once
both passed the check, so $5 was transferred twice from a $5 card. The
author's suggested fix was a pessimistic lock (FOR UPDATE).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from realworld.db import get_session
from realworld.models import GiftCard

router = APIRouter()


class CardTransfer(BaseModel):
    from_card: int
    to_card: int
    amount: int


@router.post("/cards/transfer")
async def transfer_balance(body: CardTransfer, session: AsyncSession = Depends(get_session)):
    source = await session.get(GiftCard, body.from_card)
    target = await session.get(GiftCard, body.to_card)
    if source is None or target is None:
        raise HTTPException(status_code=404, detail="card not found")
    if source.balance < body.amount:
        raise HTTPException(status_code=400, detail="not enough on the card")
    source.balance = source.balance - body.amount
    target.balance = target.balance + body.amount
    await session.commit()
    return {"from_balance": source.balance, "to_balance": target.balance}
