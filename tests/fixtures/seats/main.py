from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from sqlalchemy import create_engine, update  # noqa: F401 - the fix needs update
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column


class Base(DeclarativeBase):
    pass


class Seat(Base):
    __tablename__ = "seats"
    id: Mapped[int] = mapped_column(primary_key=True)
    booked_by: Mapped[int | None]


class Booking(BaseModel):
    seat_id: int
    user_id: int


engine = create_engine("sqlite:///seats.db", connect_args={"timeout": 10})
app = FastAPI()


@app.get("/health")
def health():
    return {}


@app.post("/admin/reset")
def reset():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Seat(id=1, booked_by=None))
        session.commit()
    return {}


@app.post("/seats/book")
def book_seat(body: Booking):
    with Session(engine) as session:
        seat = session.get(Seat, body.seat_id)
        if seat is None:
            raise HTTPException(404, "no such seat")
        if seat.booked_by is not None:
            raise HTTPException(409, "already booked")
        seat.booked_by = body.user_id
        session.commit()
    return {"booked_by": body.user_id}
