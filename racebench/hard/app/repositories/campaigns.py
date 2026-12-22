from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Campaign, VoucherClaim


async def find(session: AsyncSession, campaign_id: int) -> Campaign:
    return await session.get_one(Campaign, campaign_id)


def record_claim(session: AsyncSession, campaign: Campaign, user_id: int) -> None:
    campaign.vouchers_left = campaign.vouchers_left - 1
    session.add(VoucherClaim(campaign_id=campaign.id, user_id=user_id))
