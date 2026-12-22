"""Rebuilt from: "critical problem - race condition in 'check is in db' /
'insert in db' (IS_NOT_IN_DB)", web2py-users, 6 May 2008.

web2py's IS_NOT_IN_DB validator read the table, then the form inserted. Two
parallel submissions both passed validation and the reporter got two
identical user records. The maintainer pointed to a database unique
constraint instead of changing the validator.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from realworld.db import get_session
from realworld.models import Registration

router = APIRouter()


class Register(BaseModel):
    username: str


@router.post("/register")
async def register(body: Register, session: AsyncSession = Depends(get_session)):
    taken = await session.scalar(
        select(func.count()).select_from(Registration).where(Registration.username == body.username)
    )
    if taken:
        raise HTTPException(status_code=409, detail="username taken")
    row = Registration(username=body.username)
    session.add(row)
    await session.commit()
    return {"id": row.id}
