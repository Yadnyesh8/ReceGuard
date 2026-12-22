from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import Conflict
from app.locks import hold
from app.repositories import campaigns


async def claim(session: AsyncSession, campaign_id: int, user_id: int) -> None:
    async with hold(f"user:{user_id}"):
        campaign = await campaigns.find(session, campaign_id)
        if campaign.vouchers_left < 1:
            raise Conflict("no vouchers left")
        campaigns.record_claim(session, campaign, user_id)
        await session.commit()
