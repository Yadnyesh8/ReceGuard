"""Rebuilt from the title of HackerOne report #509629 (InnoGames): "Race
condition in activating email resulting in infinite amount of diamonds
received". Only the title is public. Verifying the email grants diamonds
once.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from realworld.db import get_session
from realworld.models import DiamondGrant, Player

router = APIRouter()

ACTIVATION_REWARD = 50


@router.post("/players/{player_id}/activate-email")
async def activate_email(player_id: int, session: AsyncSession = Depends(get_session)):
    player = await session.get(Player, player_id)
    if player is None:
        raise HTTPException(status_code=404, detail="no such player")
    if player.email_verified:
        raise HTTPException(status_code=409, detail="email already verified")
    player.email_verified = True
    player.diamonds += ACTIVATION_REWARD
    session.add(DiamondGrant(player_id=player.id, amount=ACTIVATION_REWARD))
    await session.commit()
    return {"diamonds": player.diamonds}
