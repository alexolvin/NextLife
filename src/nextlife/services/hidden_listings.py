"""Hide marketplace listings from buy-search for 90 days.

Rule K-1: Module must strictly be <= 400 lines.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from nextlife.core.exceptions import NextLifeError
from nextlife.services.listing_text import extract_listing_id
from nextlife.storage.models import BuyCandidate, HiddenListing

HIDDEN_LISTING_TTL = timedelta(days=90)


class HiddenListingError(NextLifeError):
    """A hide or restore request cannot be applied."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def hide_candidate(
    session: Session,
    candidate_id: str,
    reason: str | None = None,
) -> tuple[HiddenListing, bool]:
    """Hide the listing behind a stored candidate. Returns (row, already_hidden)."""
    candidate = session.get(BuyCandidate, candidate_id)
    if candidate is None:
        raise HiddenListingError("Кандидат не найден", status_code=404)
    return hide_url(
        session,
        marketplace_key=candidate.marketplace_key,
        external_url=candidate.external_url,
        title=_title_of(candidate),
        reason=reason,
    )


def hide_url(
    session: Session,
    marketplace_key: str,
    external_url: str,
    title: str | None = None,
    reason: str | None = None,
) -> tuple[HiddenListing, bool]:
    """Hide by URL. Repeating the same listing updates the snapshot and does not duplicate."""
    key = (marketplace_key or "").strip().lower()
    url = (external_url or "").strip()
    if not key or not url:
        raise HiddenListingError("Нужны площадка и ссылка на объявление")
    listing_id = extract_listing_id(key, url)
    if not listing_id:
        raise HiddenListingError(
            "Не удалось извлечь стабильный идентификатор объявления из ссылки"
        )

    clean_title = (title or "").strip()
    clean_reason = _clean_reason(reason)
    existing = _find(session, key, listing_id)
    if existing is not None:
        _refresh(existing, url, clean_title, clean_reason, reason_given=reason is not None)
        return existing, True

    row = HiddenListing(
        marketplace_key=key,
        listing_id=listing_id,
        external_url=url,
        title=clean_title,
        reason=clean_reason,
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:
        existing = _find(session, key, listing_id)
        if existing is None:
            raise
        _refresh(existing, url, clean_title, clean_reason, reason_given=reason is not None)
        return existing, True
    return row, False


def list_hidden(session: Session) -> list[HiddenListing]:
    """Active hidden listings, newest first."""
    return list(
        session.scalars(
            select(HiddenListing).order_by(HiddenListing.created_at.desc())
        ).all()
    )


def restore_hidden(session: Session, hidden_id: str) -> None:
    """Remove one suppression so the listing can show up in search again."""
    row = session.get(HiddenListing, hidden_id)
    if row is None:
        raise HiddenListingError("Скрытое объявление не найдено", status_code=404)
    session.delete(row)
    session.flush()


def purge_expired_hidden_listings(
    session: Session,
    *,
    now: datetime | None = None,
    max_age: timedelta = HIDDEN_LISTING_TTL,
) -> int:
    """Delete rows older than max_age (default 90 days). Returns how many were removed."""
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    cutoff = moment - max_age
    stale = list(
        session.scalars(
            select(HiddenListing).where(HiddenListing.created_at < cutoff)
        ).all()
    )
    for row in stale:
        session.delete(row)
    if stale:
        session.flush()
    return len(stale)


def present_candidates(
    session: Session,
    raw_candidates: list[BuyCandidate],
    condition_filter: str = "all",
    type_filter: str = "all",
    sort: str = "total_asc",
) -> list[dict[str, Any]]:
    """Format candidates and drop those whose listing is hidden."""
    from nextlife.services.buy import format_candidates

    rows = format_candidates(
        raw_candidates,
        condition_filter=condition_filter,
        type_filter=type_filter,
        sort=sort,
    )
    return exclude_hidden_candidates(session, rows)


def exclude_hidden_candidates(
    session: Session,
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Drop rows whose (marketplace_key, listing id from URL) is hidden."""
    pairs = {
        (row.marketplace_key, row.listing_id)
        for row in session.scalars(select(HiddenListing)).all()
    }
    if not pairs:
        return rows
    kept: list[dict[str, Any]] = []
    for row in rows:
        key = str(row.get("marketplace_key") or "").strip().lower()
        listing_id = extract_listing_id(key, str(row.get("external_url") or ""))
        if listing_id and (key, listing_id) in pairs:
            continue
        kept.append(row)
    return kept


def serialize_hidden(row: HiddenListing) -> dict[str, Any]:
    """JSON body for one hidden listing."""
    created = row.created_at.isoformat() if row.created_at else None
    return {
        "id": row.id,
        "marketplace_key": row.marketplace_key,
        "listing_id": row.listing_id,
        "external_url": row.external_url,
        "title": row.title,
        "reason": row.reason,
        "created_at": created,
    }


def _find(session: Session, marketplace_key: str, listing_id: str) -> HiddenListing | None:
    return session.scalar(
        select(HiddenListing).where(
            HiddenListing.marketplace_key == marketplace_key,
            HiddenListing.listing_id == listing_id,
        )
    )


def _refresh(
    row: HiddenListing,
    url: str,
    title: str,
    reason: str | None,
    *,
    reason_given: bool,
) -> None:
    """Update the snapshot. created_at stays, so the 90-day clock does not restart."""
    if url:
        row.external_url = url
    if title:
        row.title = title
    if reason_given:
        row.reason = reason


def _clean_reason(reason: str | None) -> str | None:
    if reason is None:
        return None
    text = reason.strip()
    return text or None


def _title_of(candidate: BuyCandidate) -> str:
    raw = candidate.verdict
    data: Any
    if isinstance(raw, dict):
        data = raw
    elif isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {}
    else:
        data = {}
    if not isinstance(data, dict):
        return ""
    return str(data.get("title_original") or data.get("title_ru") or "").strip()
