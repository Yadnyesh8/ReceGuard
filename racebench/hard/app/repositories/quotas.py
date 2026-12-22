from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Quota, QuotaUse


async def find(session: AsyncSession, quota_id: int) -> Quota:
    return await session.get_one(Quota, quota_id)


def record_use(session: AsyncSession, quota: Quota) -> None:
    quota.used = quota.used + 1
    session.add(QuotaUse(quota_id=quota.id))
