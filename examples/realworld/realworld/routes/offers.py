"""Rebuilt from: HackerOne report #1849626 (Stripe), described in "How a
Business Logic Vulnerability Led to Unlimited Discount Redemption",
HackerOne blog, 1 November 2024.

A merchant accepts a one-time fee-discount offer. Thirty parallel calls to
the accept endpoint each applied the discount. Stripe's first fix added a
check that was itself still racy.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from realworld.db import get_session
from realworld.models import FeeCredit, FeeOffer

router = APIRouter()


@router.post("/offers/{offer_id}/accept")
async def accept_offer(offer_id: int, session: AsyncSession = Depends(get_session)):
    offer = (await session.execute(select(FeeOffer).where(FeeOffer.id == offer_id))).scalar_one()
    if offer.accepted:
        raise HTTPException(status_code=409, detail="offer already accepted")
    session.add(FeeCredit(offer_id=offer.id, volume=offer.volume))
    offer.accepted = True
    await session.commit()
    return {"fee_free_volume": offer.volume}
