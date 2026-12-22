from pydantic import BaseModel, Field

# Largest value a PostgreSQL BIGINT can hold.
BIGINT_MAX = 2**63 - 1


class WithdrawRequest(BaseModel):
    # strict: no coercion of "5", 5.0 or true into an amount of money.
    wallet_id: int = Field(strict=True, ge=-BIGINT_MAX, le=BIGINT_MAX)
    # A zero or negative amount would be a no-op or a deposit.
    amount: int = Field(strict=True, gt=0, le=BIGINT_MAX)


class BalanceResponse(BaseModel):
    balance: int
