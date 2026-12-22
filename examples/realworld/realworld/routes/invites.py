"""Rebuilt from the title of HackerOne report #115007 (Keybase): "Race
conditions can be used to bypass invitation limit". Only the title is
public. Written with raw SQL, as plenty of real handlers are.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from realworld.db import get_session

router = APIRouter()


class Invite(BaseModel):
    inviter_id: int
    email: str


@router.post("/invites")
async def send_invite(body: Invite, session: AsyncSession = Depends(get_session)):
    left = await session.scalar(
        text("SELECT invites_left FROM inviters WHERE id = :id"), {"id": body.inviter_id}
    )
    if left is None:
        raise HTTPException(status_code=404, detail="unknown inviter")
    if left < 1:
        raise HTTPException(status_code=403, detail="no invitations left")
    await session.execute(
        text("UPDATE inviters SET invites_left = :left WHERE id = :id"),
        {"left": left - 1, "id": body.inviter_id},
    )
    await session.execute(
        text("INSERT INTO invitations (inviter_id, email) VALUES (:id, :email)"),
        {"id": body.inviter_id, "email": body.email},
    )
    await session.commit()
    return {"invites_left": left - 1}
