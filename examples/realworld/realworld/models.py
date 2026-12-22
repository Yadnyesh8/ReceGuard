"""Tables for endpoints rebuilt from public race-condition reports.

Each vulnerable table pairs a counter or flag with a ledger of what was
granted, because an ORM read-modify-write can make two racing requests write
the SAME value. The ledger is what lets the invariant see the second grant.
"""

from __future__ import annotations

from sqlalchemy import Boolean, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


# Starbucks gift-card transfer (sakurity.com, 2015)
class GiftCard(Base):
    __tablename__ = "gift_cards"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner: Mapped[str] = mapped_column(String(128), nullable=False)
    balance: Mapped[int] = mapped_column(Integer, nullable=False)


# Stripe fee discount (HackerOne #1849626)
class FeeOffer(Base):
    __tablename__ = "fee_offers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    merchant: Mapped[str] = mapped_column(String(128), nullable=False)
    volume: Mapped[int] = mapped_column(Integer, nullable=False)
    accepted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class FeeCredit(Base):
    __tablename__ = "fee_credits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    offer_id: Mapped[int] = mapped_column(ForeignKey("fee_offers.id"), nullable=False)
    volume: Mapped[int] = mapped_column(Integer, nullable=False)


# Reverb gift-card redemption (HackerOne #759247)
class GiftCode(Base):
    __tablename__ = "gift_codes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    redeemed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class StoreCredit(Base):
    __tablename__ = "store_credits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    gift_code_id: Mapped[int] = mapped_column(ForeignKey("gift_codes.id"), nullable=False)
    username: Mapped[str] = mapped_column(String(128), nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)


# web2py IS_NOT_IN_DB (web2py-users, 2008)
class Registration(Base):
    __tablename__ = "registrations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(128), nullable=False)


# Keybase invitation limit (HackerOne #115007)
class Inviter(Base):
    __tablename__ = "inviters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(128), nullable=False)
    invites_left: Mapped[int] = mapped_column(Integer, nullable=False)


class Invitation(Base):
    __tablename__ = "invitations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    inviter_id: Mapped[int] = mapped_column(ForeignKey("inviters.id"), nullable=False)
    email: Mapped[str] = mapped_column(String(256), nullable=False)


# Shopify staff accounts (HackerOne #176127)
class Store(Base):
    __tablename__ = "stores"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    staff_limit: Mapped[int] = mapped_column(Integer, nullable=False)


class StaffMember(Base):
    __tablename__ = "staff_members"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    store_id: Mapped[int] = mapped_column(ForeignKey("stores.id"), nullable=False)
    email: Mapped[str] = mapped_column(String(256), nullable=False)


# Instacart coupon redemption (HackerOne #157996)
class Promo(Base):
    __tablename__ = "promos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    discount: Mapped[int] = mapped_column(Integer, nullable=False)


class PromoRedemption(Base):
    __tablename__ = "promo_redemptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    promo_id: Mapped[int] = mapped_column(ForeignKey("promos.id"), nullable=False)
    customer_id: Mapped[int] = mapped_column(Integer, nullable=False)


# Urban Dictionary definition votes (HackerOne #152717)
class Definition(Base):
    __tablename__ = "definitions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    term: Mapped[str] = mapped_column(String(128), nullable=False)
    thumbs_up: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class Vote(Base):
    __tablename__ = "votes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    definition_id: Mapped[int] = mapped_column(ForeignKey("definitions.id"), nullable=False)
    voter: Mapped[str] = mapped_column(String(128), nullable=False)


# InnoGames email activation reward (HackerOne #509629)
class Player(Base):
    __tablename__ = "players"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(256), nullable=False)
    email_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    diamonds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class DiamondGrant(Base):
    __tablename__ = "diamond_grants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.id"), nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)


# Correctly written: the upsert target for the safe registration endpoint.
class Handle(Base):
    __tablename__ = "handles"
    __table_args__ = (UniqueConstraint("name", name="uq_handles_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
