"""Rebuilt from the title of HackerOne report #176127 (Shopify): "race
condition in adding team members". Only the title is public. The plan's
staff-account limit is checked, then the member is added.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from realworld.db import get_session
from realworld.services.staff import StaffLimitReached, add_staff

router = APIRouter()


class NewStaff(BaseModel):
    email: str


@router.post("/stores/{store_id}/staff")
async def create_staff(store_id: int, body: NewStaff, session: AsyncSession = Depends(get_session)):
    try:
        member = await add_staff(session, store_id, body.email)
    except StaffLimitReached:
        raise HTTPException(status_code=403, detail="staff limit reached") from None
    return {"id": member.id}
