"""Rebuilt from the title of HackerOne report #759247 (Reverb.com): "Race
Condition allows to redeem multiple times gift cards which leads to free
money". Only the title is public, so the shape below is the plain reading
of it: check the code is unused, credit the account, mark it used.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from realworld.db import get_session
from realworld.models import GiftCode, StoreCredit

router = APIRouter()


class Redeem(BaseModel):
    code: str
    username: str


@router.post("/gift-codes/redeem")
async def redeem_gift_code(body: Redeem, session: AsyncSession = Depends(get_session)):
    gift = await session.scalar(select(GiftCode).where(GiftCode.code == body.code))
    if gift is None:
        raise HTTPException(status_code=404, detail="unknown code")
    if gift.redeemed:
        raise HTTPException(status_code=409, detail="code already used")
    session.add(StoreCredit(gift_code_id=gift.id, username=body.username, amount=gift.amount))
    gift.redeemed = True
    await session.commit()
    return {"credited": gift.amount}
