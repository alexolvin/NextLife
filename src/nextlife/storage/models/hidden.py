"""Hidden buy-search listings. Rows older than 90 days are deleted by the worker."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from nextlife.storage.models.core import Base, utc_now


class HiddenListing(Base):
    """One suppressed marketplace listing, keyed by the stable id from its URL."""

    __tablename__ = "hidden_listings"
    __table_args__ = (
        UniqueConstraint(
            "marketplace_key",
            "listing_id",
            name="uq_hidden_listings_mp_listing",
        ),
        Index("idx_hidden_listings_created_at", "created_at"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    marketplace_key: Mapped[str] = mapped_column(String(50), nullable=False)
    listing_id: Mapped[str] = mapped_column(String(255), nullable=False)
    external_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
