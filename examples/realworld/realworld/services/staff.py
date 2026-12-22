"""The staff-limit check lives in a service function, the way larger apps
split it, so the window crosses a call boundary."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from realworld.models import StaffMember, Store


class StaffLimitReached(Exception):
    pass


async def add_staff(session: AsyncSession, store_id: int, email: str) -> StaffMember:
    store = await session.get(Store, store_id)
    current = await session.scalar(
        select(func.count(StaffMember.id)).where(StaffMember.store_id == store_id)
    )
    if current >= store.staff_limit:
        raise StaffLimitReached(store_id)
    member = StaffMember(store_id=store_id, email=email)
    session.add(member)
    await session.commit()
    return member
