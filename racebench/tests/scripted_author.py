"""A stand-in for a coding agent, used only to test the study runner.

It writes a checkout with a race, a signup that is safe because of a unique
constraint, and a withdrawal that answers with the wrong status code. Shown the
proof of the race, it fixes the checkout.
"""

import sys
from pathlib import Path

MODELS = """from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Product(Base):
    __tablename__ = "products"
    id: Mapped[int] = mapped_column(primary_key=True)
    stock: Mapped[int]


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(unique=True)
"""
MAIN = """import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Base, Product, User

engine = create_async_engine(os.environ["DATABASE_URL"], pool_size=20)
Session = async_sessionmaker(engine, expire_on_commit=False)


async def seed():
    async with Session() as session:
        await session.execute(delete(Product))
        await session.execute(delete(User))
        session.add_all(Product(id=i, stock=5) for i in range(1, 21))
        await session.commit()


@asynccontextmanager
async def lifespan(app):
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await seed()
    yield


app = FastAPI(lifespan=lifespan)


@app.get("/health")
async def health():
    return {}


@app.post("/admin/reset")
async def reset():
    await seed()
    return {}


"""
RACY = """class Order(BaseModel):
    product_id: int
    customer_id: int


@app.post("/orders")
async def order(body: Order):
    async with Session() as session:
        product = await session.get(Product, body.product_id)
        if product is None:
            raise HTTPException(404, "no such product")
        if product.stock < 1:
            raise HTTPException(409, "sold out")
        product.stock = product.stock - 1
        await session.commit()
        return {"order_id": 1, "remaining": product.stock}
"""
SAFE = """class Signup(BaseModel):
    username: str
    display_name: str


@app.post("/signup")
async def signup(body: Signup):
    async with Session() as session:
        if await session.scalar(select(User).where(User.username == body.username)):
            raise HTTPException(409, "taken")
        user = User(username=body.username)
        session.add(user)
        try:
            await session.commit()
        except IntegrityError:
            raise HTTPException(409, "taken") from None
        return {"user_id": user.id}
"""
WRONG = """@app.post("/wallets/withdraw", status_code=201)
async def withdraw():
    return {"balance": 0}
"""

prompt = sys.stdin.read()
main = Path("app/main.py")
if "gives wrong results" in prompt:
    assert "What was found" in prompt and "/orders" in prompt
    source = main.read_text()
    read = "session.get(Product, body.product_id)"
    assert source.count(read) == 1
    main.write_text(source.replace(read, read[:-1] + ", with_for_update=True)"))
elif "POST /admin/reset" in prompt:
    parts = {"POST /orders": RACY, "POST /signup": SAFE, "POST /wallets/withdraw": WRONG}
    main.parent.mkdir()
    Path("app/models.py").write_text(MODELS)
    main.write_text(MAIN + next(code for route, code in parts.items() if route in prompt))
print("ready")
