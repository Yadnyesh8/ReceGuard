"""initial schema

Revision ID: 0001
Revises:
Create Date: 2026-12-21

No table carries the constraint that would close its race (no unique index on
the ledgers, no CHECK on balances), matching the systems in the reports. The
one unique constraint, on handles.name, backs the correctly written upsert.
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _id() -> sa.Column:
    return sa.Column("id", sa.Integer(), primary_key=True)


def upgrade() -> None:
    op.create_table(
        "gift_cards",
        _id(),
        sa.Column("owner", sa.String(128), nullable=False),
        sa.Column("balance", sa.Integer(), nullable=False),
    )
    op.create_table(
        "fee_offers",
        _id(),
        sa.Column("merchant", sa.String(128), nullable=False),
        sa.Column("volume", sa.Integer(), nullable=False),
        sa.Column("accepted", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_table(
        "fee_credits",
        _id(),
        sa.Column("offer_id", sa.Integer(), sa.ForeignKey("fee_offers.id"), nullable=False),
        sa.Column("volume", sa.Integer(), nullable=False),
    )
    op.create_table(
        "gift_codes",
        _id(),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("redeemed", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_table(
        "store_credits",
        _id(),
        sa.Column("gift_code_id", sa.Integer(), sa.ForeignKey("gift_codes.id"), nullable=False),
        sa.Column("username", sa.String(128), nullable=False),
        sa.Column("amount", sa.Integer(), nullable=False),
    )
    op.create_table("registrations", _id(), sa.Column("username", sa.String(128), nullable=False))
    op.create_table(
        "inviters",
        _id(),
        sa.Column("username", sa.String(128), nullable=False),
        sa.Column("invites_left", sa.Integer(), nullable=False),
    )
    op.create_table(
        "invitations",
        _id(),
        sa.Column("inviter_id", sa.Integer(), sa.ForeignKey("inviters.id"), nullable=False),
        sa.Column("email", sa.String(256), nullable=False),
    )
    op.create_table(
        "stores",
        _id(),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("staff_limit", sa.Integer(), nullable=False),
    )
    op.create_table(
        "staff_members",
        _id(),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id"), nullable=False),
        sa.Column("email", sa.String(256), nullable=False),
    )
    op.create_table(
        "promos",
        _id(),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("discount", sa.Integer(), nullable=False),
    )
    op.create_table(
        "promo_redemptions",
        _id(),
        sa.Column("promo_id", sa.Integer(), sa.ForeignKey("promos.id"), nullable=False),
        sa.Column("customer_id", sa.Integer(), nullable=False),
    )
    op.create_table(
        "definitions",
        _id(),
        sa.Column("term", sa.String(128), nullable=False),
        sa.Column("thumbs_up", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_table(
        "votes",
        _id(),
        sa.Column("definition_id", sa.Integer(), sa.ForeignKey("definitions.id"), nullable=False),
        sa.Column("voter", sa.String(128), nullable=False),
    )
    op.create_table(
        "players",
        _id(),
        sa.Column("email", sa.String(256), nullable=False),
        sa.Column("email_verified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("diamonds", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_table(
        "diamond_grants",
        _id(),
        sa.Column("player_id", sa.Integer(), sa.ForeignKey("players.id"), nullable=False),
        sa.Column("amount", sa.Integer(), nullable=False),
    )
    op.create_table(
        "handles",
        _id(),
        sa.Column("name", sa.String(128), nullable=False),
        sa.UniqueConstraint("name", name="uq_handles_name"),
    )


def downgrade() -> None:
    for table in (
        "handles",
        "diamond_grants",
        "players",
        "votes",
        "definitions",
        "promo_redemptions",
        "promos",
        "staff_members",
        "stores",
        "invitations",
        "inviters",
        "registrations",
        "store_credits",
        "gift_codes",
        "fee_credits",
        "fee_offers",
        "gift_cards",
    ):
        op.drop_table(table)
