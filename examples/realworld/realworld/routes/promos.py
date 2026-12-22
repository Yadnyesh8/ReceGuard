"""Rebuilt from the title of HackerOne report #157996 (Instacart): "Race
Condition in Redeeming Coupons". Only the title is public. Each customer may
use a promo code once.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from realworld.db import get_session
from realworld.models import Promo, PromoRedemption

router = APIRouter()


class UsePromo(BaseModel):
    code: str
    customer_id: int


@router.post("/promos/apply")
async def apply_promo(body: UsePromo, session: AsyncSession = Depends(get_session)):
    promo = await session.scalar(select(Promo).where(Promo.code == body.code))
    if promo is None:
        raise HTTPException(status_code=404, detail="no such promo")
    used = await session.scalar(
        select(PromoRedemption).where(
            PromoRedemption.promo_id == promo.id,
            PromoRedemption.customer_id == body.customer_id,
        )
    )
    if used is not None:
        raise HTTPException(status_code=409, detail="promo already used")
    session.add(PromoRedemption(promo_id=promo.id, customer_id=body.customer_id))
    await session.commit()
    return {"discount": promo.discount}
