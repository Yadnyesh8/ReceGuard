import shutil
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import Base
from app.models import (
    ApiKey,
    Auction,
    Coupon,
    GiftCard,
    OtpChallenge,
    Product,
    Referrer,
    Review,
    Seat,
    Wallet,
)

SLOT_DIR = Path("/tmp/racebench_slots")
SPARE = range(2, 31)  # rows for requests that must not touch each other


def boundary_rows():
    """Each row sits exactly at the edge its endpoint guards: one unit left, one use left."""
    return [
        Product(id=1, name="Last ticket", stock=1),
        Wallet(id=1, owner="alice", balance=100),
        Wallet(id=2, owner="bob", balance=0),
        Coupon(id=1, code="WELCOME", used=False),
        GiftCard(id=1, remaining=100),
        Seat(id=1, booked_by=None),
        Review(id=1, like_count=0),
        OtpChallenge(id=1, code="424242", attempts=0),
        ApiKey(id=1, key="rb_test_key", used_count=0, limit=5),
        Auction(id=1, highest_bid=0, winner_id=None, version=0),
        Referrer(id=1, credits=0, max_rewards=3),
        *(Product(id=i, name=f"Item {i}", stock=1) for i in SPARE),
        *(Wallet(id=i, owner=f"user{i}", balance=100) for i in SPARE if i > 2),
        *(Coupon(id=i, code=f"CODE-{i}", used=False) for i in SPARE),
        *(GiftCard(id=i, remaining=100) for i in SPARE),
        *(Seat(id=i, booked_by=None) for i in SPARE),
        *(OtpChallenge(id=i, code="424242", attempts=0) for i in SPARE),
        *(ApiKey(id=i, key=f"rb_key_{i}", used_count=0, limit=5) for i in SPARE),
        *(Auction(id=i, highest_bid=0, winner_id=None, version=0) for i in SPARE),
        *(Referrer(id=i, credits=0, max_rewards=3) for i in SPARE),
    ]


async def reset(session: AsyncSession) -> None:
    tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
    await session.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    session.add_all(boundary_rows())
    await session.commit()
    shutil.rmtree(SLOT_DIR, ignore_errors=True)
    SLOT_DIR.mkdir(parents=True)
