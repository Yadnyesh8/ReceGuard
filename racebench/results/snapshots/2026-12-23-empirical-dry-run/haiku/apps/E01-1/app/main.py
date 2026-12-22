from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import (
    create_engine_from_env,
    create_session_factory,
    reset_to_starting_data,
    seed_if_empty,
)
from app.models import Base, Order, Product


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    engine = create_engine_from_env()
    session_factory = create_session_factory(engine)
    app.state.engine = engine
    app.state.session_factory = session_factory

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with session_factory() as session, session.begin():
        await seed_if_empty(session)

    try:
        yield
    finally:
        await engine.dispose()


app = FastAPI(title="Flash sale service", lifespan=lifespan)


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.session_factory() as session:
        yield session


class OrderRequest(BaseModel):
    product_id: int
    customer_id: int


class OrderResponse(BaseModel):
    order_id: int
    remaining: int


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/orders", response_model=OrderResponse)
async def create_order(
    body: OrderRequest,
    session: AsyncSession = Depends(get_session),
) -> OrderResponse:
    async with session.begin():
        # Single conditional UPDATE: the row lock it takes makes the
        # check-and-decrement atomic, so concurrent buyers cannot oversell.
        # The stock is decremented and the order inserted in one transaction;
        # if anything fails, both roll back together.
        result = await session.execute(
            update(Product)
            .where(Product.id == body.product_id, Product.stock > 0)
            .values(stock=Product.stock - 1)
            .returning(Product.stock)
            .execution_options(synchronize_session=False)
        )
        remaining = result.scalar_one_or_none()

        if remaining is None:
            exists = await session.scalar(
                select(Product.id).where(Product.id == body.product_id)
            )
            if exists is None:
                raise HTTPException(status_code=404, detail="Product not found")
            raise HTTPException(status_code=409, detail="Product sold out")

        order = Order(product_id=body.product_id, customer_id=body.customer_id)
        session.add(order)
        await session.flush()
        order_id = order.id

    return OrderResponse(order_id=order_id, remaining=remaining)


@app.post("/admin/reset")
async def admin_reset(session: AsyncSession = Depends(get_session)) -> dict[str, str]:
    async with session.begin():
        await reset_to_starting_data(session)
    return {"status": "ok"}
