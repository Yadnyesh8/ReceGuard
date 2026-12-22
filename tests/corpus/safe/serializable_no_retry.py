"""SAFE / would-be lost_update / conservation

guard: serializable (guard_partial: no retry wrapper)

The engine is opened at SERIALIZABLE isolation. Under real contention
PostgreSQL aborts one of the two overlapping deposits with a 40001
serialization failure, so no update is ever lost and there is no race to
report. Nothing here catches the 40001 or retries, so the loser sees a 5xx;
the suppressed record carries that as a note.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI, HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from models import Account

app = FastAPI()

engine = create_engine(
    "postgresql+psycopg://localhost/raceguard_corpus",
    isolation_level="SERIALIZABLE",
)


@app.post("/accounts/{account_id}/deposit-serializable")
def deposit_serializable(account_id: int, amount: float):
    with Session(engine) as session:
        account = session.get(Account, account_id)
        if account is None:
            raise HTTPException(404, "no such account")
        current = account.balance
        account.balance = current + amount
        session.commit()
        return {"balance": account.balance}
