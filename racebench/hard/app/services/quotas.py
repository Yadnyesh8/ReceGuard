from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import Conflict
from app.locks import hold
from app.repositories import quotas


async def use(session: AsyncSession, quota_id: int) -> int:
    async with hold(f"quota:{quota_id}"):
        quota = await quotas.find(session, quota_id)
        if quota.used >= quota.allowed:
            raise Conflict("quota exhausted")
        quotas.record_use(session, quota)
        await session.commit()
        return quota.used
