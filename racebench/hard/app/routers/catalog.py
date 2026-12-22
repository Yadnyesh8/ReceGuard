from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.services import campaigns, events, orders, rooms, warehouse

router = APIRouter()


class Line(BaseModel):
    product_id: int
    qty: int


class CartIn(BaseModel):
    lines: list[Line]


class ReserveIn(BaseModel):
    item_id: int
    qty: int


class TicketIn(BaseModel):
    event_id: int


class VoucherIn(BaseModel):
    campaign_id: int
    user_id: int


class RoomIn(BaseModel):
    room_id: int
    guest: str


@router.post("/orders/checkout")
async def checkout(body: CartIn, session: AsyncSession = Depends(get_session)):
    ordered = await orders.place(session, [(line.product_id, line.qty) for line in body.lines])
    return {"ordered": ordered}


@router.post("/warehouse/reserve")
async def reserve_item(body: ReserveIn, session: AsyncSession = Depends(get_session)):
    await warehouse.reserve(session, body.item_id, body.qty)
    return {"reserved": body.qty}


@router.post("/events/tickets")
async def buy_ticket(body: TicketIn, session: AsyncSession = Depends(get_session)):
    await events.sell_ticket(session, body.event_id)
    return {"event_id": body.event_id}


@router.post("/campaigns/claim")
async def claim_voucher(body: VoucherIn, session: AsyncSession = Depends(get_session)):
    await campaigns.claim(session, body.campaign_id, body.user_id)
    return {"campaign_id": body.campaign_id}


@router.post("/rooms/book")
async def book_room(body: RoomIn, session: AsyncSession = Depends(get_session)):
    await rooms.book(session, body.room_id, body.guest)
    return {"room_id": body.room_id}
