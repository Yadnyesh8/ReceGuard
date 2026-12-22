from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories import credits

_processed: set[str] = set()


async def receive(session: AsyncSession, event_id: str, account_id: int, amount: int) -> bool:
    if event_id in _processed:
        return False
    await credits.add(session, account_id, amount)
    _processed.add(event_id)
    return True


def forget_all() -> None:
    _processed.clear()
