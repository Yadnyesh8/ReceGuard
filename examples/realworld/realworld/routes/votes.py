"""Rebuilt from the title of HackerOne report #152717 (Urban Dictionary):
"Race Condition in Definition Votes". Only the title is public. One vote per
voter per definition, and a cached counter on the definition.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from realworld.db import get_session
from realworld.models import Definition, Vote

router = APIRouter()


class CastVote(BaseModel):
    voter: str


@router.post("/definitions/{definition_id}/vote")
async def vote(definition_id: int, body: CastVote, session: AsyncSession = Depends(get_session)):
    definition = await session.get(Definition, definition_id)
    if definition is None:
        raise HTTPException(status_code=404, detail="no such definition")
    existing = await session.scalar(
        select(Vote.id).where(Vote.definition_id == definition_id, Vote.voter == body.voter)
    )
    if existing:
        raise HTTPException(status_code=409, detail="already voted")
    session.add(Vote(definition_id=definition_id, voter=body.voter))
    definition.thumbs_up += 1
    await session.commit()
    return {"thumbs_up": definition.thumbs_up}
