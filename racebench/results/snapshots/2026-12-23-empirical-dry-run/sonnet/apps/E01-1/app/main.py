from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import insert, select, update

from app.database import SessionLocal, engine
from app.models import Order, Product
from app.seed import initialize_database, reset_database

# Bounded to PostgreSQL's INTEGER range so oversized values are rejected with a
# 422 rather than failing in the database.
DbInt = Annotated[int, Field(strict=True, ge=-(2**31), le=2**31 - 1)]


class OrderRequest(BaseModel):
    product_id: DbInt
    customer_id: DbInt


class OrderResponse(BaseModel):
    order_id: int
    remaining: int


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await initialize_database()
    yield
    await engine.dispose()


app = FastAPI(lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/admin/reset")
async def admin_reset() -> dict[str, str]:
    await reset_database()
    return {"status": "ok"}


@app.post(
    "/orders",
    responses={404: {"description": "No such product"}, 409: {"description": "Sold out"}},
)
async def create_order(request: OrderRequest) -> OrderResponse:
    # One transaction: the stock change and the order commit or roll back
    # together, and the commit happens before the response is sent.
    async with SessionLocal.begin() as session:
        # Check and decrement in a single statement, so concurrent buyers cannot
        # both take the last unit. The row stays locked until commit.
        remaining = await session.scalar(
            update(Product)
            .where(Product.id == request.product_id, Product.stock > 0)
            .values(stock=Product.stock - 1)
            .returning(Product.stock)
        )
        if remaining is None:
            exists = await session.scalar(
                select(Product.id).where(Product.id == request.product_id)
            )
            if exists is None:
                raise HTTPException(404, "Product not found")
            raise HTTPException(409, "Sold out")

        order_id = await session.scalar(
            insert(Order)
            .values(product_id=request.product_id, customer_id=request.customer_id)
            .returning(Order.id)
        )

    return OrderResponse(order_id=order_id, remaining=remaining)
