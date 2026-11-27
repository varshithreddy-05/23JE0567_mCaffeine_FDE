"""Database tables.

    users ──< sessions
      │
      └──< purchase_orders ──< po_line_items
                 │
                 ├──< po_documents   (every PDF ever attached; the extraction snapshot lives here)
                 └──< po_events      (append-only history: who, what, when, remark)
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import (JSON, BigInteger, Boolean, CheckConstraint, Date, DateTime, ForeignKey, Index, Integer,
                        String, Text, UniqueConstraint, func)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base, Money


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Status:
    DRAFT = "DRAFT"
    SUBMITTED = "SUBMITTED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    ALL = (DRAFT, SUBMITTED, APPROVED, REJECTED)


class User(Base):
    __tablename__ = "users"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    full_name: Mapped[str] = mapped_column(String(120))
    password_hash: Mapped[str] = mapped_column(String(100))
    is_creator: Mapped[bool] = mapped_column(Boolean, default=False)
    is_approver: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    @property
    def roles(self) -> list[str]:
        return [r for r, on in (("creator", self.is_creator), ("approver", self.is_approver)) if on]


class AuthSession(Base):
    """Opaque server-side sessions: logout and deactivation take effect immediately,
    and roles are re-read from `users` on every request (no stale role in a token)."""
    __tablename__ = "sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)  # sha256 of the token, never the token
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    user: Mapped[User] = relationship(lazy="joined")


class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"
    __table_args__ = (
        # The PO number guard lives in the database, so two simultaneous uploads can't both win.
        UniqueConstraint("po_number_key", name="uq_po_number_key"),
        CheckConstraint("status IN ('DRAFT','SUBMITTED','APPROVED','REJECTED')", name="ck_po_status"),
        # Segregation of duties, enforced by Postgres itself.
        CheckConstraint("decided_by IS NULL OR decided_by <> created_by", name="ck_po_no_self_decision"),
        CheckConstraint("status <> 'REJECTED' OR length(trim(coalesce(rejection_reason, ''))) > 0",
                        name="ck_po_reject_has_reason"),
        Index("ix_po_status_created", "status", "created_at"),
        Index("ix_po_fingerprint", "vendor_key", "po_date", "document_total"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    po_number: Mapped[str | None] = mapped_column(String(64))
    # "PO-2026-001", "po 2026 001" and "PO–2026–001" are the same PO: compare on this key.
    po_number_key: Mapped[str | None] = mapped_column(String(64))
    po_date: Mapped[date | None] = mapped_column(Date)
    vendor_name: Mapped[str | None] = mapped_column(String(200))
    vendor_key: Mapped[str | None] = mapped_column(String(200))
    document_total: Mapped[Decimal | None] = mapped_column(Money(2))
    currency: Mapped[str] = mapped_column(String(3), default="INR")
    status: Mapped[str] = mapped_column(String(12), default=Status.DRAFT, index=True)
    extraction_method: Mapped[str] = mapped_column(String(16), default="manual")
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rejection_reason: Mapped[str | None] = mapped_column(Text)
    # Optimistic lock: bumps on every change. An approver approves the version they saw.
    version: Mapped[int] = mapped_column(Integer, default=1)

    creator: Mapped[User] = relationship(foreign_keys=[created_by], lazy="joined")
    decider: Mapped[User | None] = relationship(foreign_keys=[decided_by], lazy="joined")
    line_items: Mapped[list[POLineItem]] = relationship(
        back_populates="po", order_by="POLineItem.position", cascade="all, delete-orphan")
    documents: Mapped[list[PODocument]] = relationship(
        back_populates="po", order_by="PODocument.uploaded_at")
    events: Mapped[list[POEvent]] = relationship(back_populates="po", order_by="POEvent.id")

    @property
    def current_document(self) -> PODocument | None:
        return self.documents[-1] if self.documents else None


class POLineItem(Base):
    __tablename__ = "po_line_items"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    po_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("purchase_orders.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    sku: Mapped[str | None] = mapped_column(String(64))
    description: Mapped[str | None] = mapped_column(String(500))
    quantity: Mapped[Decimal | None] = mapped_column(Money(3))
    unit_price: Mapped[Decimal | None] = mapped_column(Money(4))
    line_total: Mapped[Decimal | None] = mapped_column(Money(2))
    po: Mapped[PurchaseOrder] = relationship(back_populates="line_items")


class PODocument(Base):
    __tablename__ = "po_documents"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    po_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("purchase_orders.id"), index=True)
    storage_key: Mapped[str] = mapped_column(String(200))           # server-generated, never user input
    original_filename: Mapped[str] = mapped_column(String(255))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64), unique=True)    # the exact same file can't come in twice
    page_count: Mapped[int] = mapped_column(Integer)
    extraction_method: Mapped[str] = mapped_column(String(16))
    # What the PDF said, frozen at upload. Never edited - used to show the approver
    # which values the creator changed before submitting.
    extraction: Mapped[dict] = mapped_column(JSON)
    uploaded_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    po: Mapped[PurchaseOrder] = relationship(back_populates="documents")


class POEvent(Base):
    """Append-only action history. No API route updates or deletes these, and a DB trigger refuses to."""
    __tablename__ = "po_events"
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    po_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("purchase_orders.id"), index=True)
    actor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(String(24))   # CREATED EDITED SUBMITTED RESUBMITTED APPROVED REJECTED DOCUMENT_ATTACHED
    from_status: Mapped[str | None] = mapped_column(String(12))
    to_status: Mapped[str | None] = mapped_column(String(12))
    remark: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict | None] = mapped_column(JSON)
    # Server time from the database clock - not the app's, and never the browser's.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor: Mapped[User] = relationship(lazy="joined")
    po: Mapped[PurchaseOrder] = relationship(back_populates="events")
