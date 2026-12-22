from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app import models as m
from app.db import Base

ROWS = range(1, 31)


async def reset(session: AsyncSession) -> None:
    tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
    await session.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    for i in ROWS:
        session.add_all(
            [
                m.Product(id=i, stock=1),
                m.Item(id=i, available=1),
                m.Event(id=i, tickets_left=1),
                m.Campaign(id=i, vouchers_left=1),
                m.Account(id=i, balance=100),
                m.SavingsAccount(id=i, balance=100),
                m.Payment(id=i, amount=100),
                m.Payout(id=i, amount=50, status="pending"),
                m.Team(id=i, seats=3),
                m.Project(id=i, max_members=3),
                m.Document(id=i, body="draft", version=1),
                m.Page(id=i, body="draft", version=1),
                m.Room(id=i, guest=None, views=0),
                m.Quota(id=i, used=0, allowed=5),
            ]
        )
    await session.commit()
