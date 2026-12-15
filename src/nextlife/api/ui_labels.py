"""Presentation labels and tone filters for UI status and platform rendering.

TZ §3.4: Single source of truth for UI labels, tones and platform names.
Rule K-1: Module must strictly be <= 400 lines.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from nextlife.connectors.registry import CONNECTOR_MAP
from nextlife.core.status import DEAL_STATUS_LABELS_RU, STATUS_LABELS_RU, ItemStatus, ListingStatus

logger = logging.getLogger("nextlife.ui_labels")

# Canonical platform titles
PLATFORM_DISPLAY_NAMES: dict[str, str] = {
    "bazos_cz": "Bazoš.cz",
    "bazos_sk": "Bazoš.sk",
    "sbazar_cz": "Sbazar.cz",
    "aukro_cz": "Aukro.cz",
    "hyperinzerce_cz": "Hyperinzerce.cz",
    "annonce_cz": "Annonce.cz",
    "trhknih_cz": "TrhKnih.cz",
    "vinted": "Vinted",
    "kleinanzeigen_de": "Kleinanzeigen",
    "olx_pl": "OLX",
    "willhaben_at": "Willhaben",
    "facebook_marketplace": "Facebook Marketplace",
    "bazar_cz": "Bazar.cz",
    "mimibazar_cz": "Mimibazar.cz",
    "ebay": "eBay",
    "zbozi_cz": "Zboží.cz",
}

# Listing statuses specific Russian labels (overriding or supplementing STATUS_LABELS_RU)
LISTING_STATUS_LABELS_RU: dict[str, str] = {
    ListingStatus.DRAFT.value: "Черновик",
    ListingStatus.APPROVED.value: "Утверждён",
    ListingStatus.QUEUED.value: "В очереди",
    ListingStatus.PUBLISHING.value: "Публикуется",
    ListingStatus.ON_MODERATION.value: "На модерации",
    ListingStatus.PUBLISHED.value: "Опубликован",
    ListingStatus.UPDATING.value: "Обновляется",
    ListingStatus.EXPIRED.value: "Истёк",
    ListingStatus.FAILED.value: "Ошибка",
    ListingStatus.UNPUBLISH_FAILED.value: "Не снято",
    ListingStatus.ARCHIVED.value: "В архиве",
}

# Tones for badges: success, warning, danger, info, neutral
STATUS_TONE_MAP: dict[str, str] = {
    # Success
    ListingStatus.PUBLISHED.value: "success",
    ItemStatus.READY_FOR_SALE.value: "success",
    ItemStatus.SOLD.value: "success",
    "PAID": "success",
    "COMPLETED": "success",
    "LIVE_VERIFIED": "success",
    # Info
    ListingStatus.APPROVED.value: "info",
    ListingStatus.QUEUED.value: "info",
    ListingStatus.PUBLISHING.value: "info",
    ListingStatus.UPDATING.value: "info",
    ItemStatus.ESTIMATED.value: "info",
    ItemStatus.PHOTOGRAPHED.value: "info",
    ItemStatus.DESCRIBED.value: "info",
    ItemStatus.MEDIA_READY.value: "info",
    ItemStatus.IN_WARRANTY.value: "info",
    "DISPATCHED": "info",
    "PROCESSED": "info",
    # Warning
    ListingStatus.ON_MODERATION.value: "warning",
    ListingStatus.EXPIRED.value: "warning",
    ItemStatus.RESERVED.value: "warning",
    ItemStatus.RETURNED.value: "warning",
    ItemStatus.AWAITING_APPROVAL.value: "warning",
    ItemStatus.PARTIALLY_PUBLISHED.value: "warning",
    "DISPUTED": "warning",
    # Danger
    ListingStatus.FAILED.value: "danger",
    ListingStatus.UNPUBLISH_FAILED.value: "danger",
    ItemStatus.DISPOSED.value: "danger",
    ItemStatus.DELETED.value: "danger",
    ItemStatus.CANCELLED.value: "danger",
    ItemStatus.BLOCKED.value: "danger",
    "ERROR": "danger",
    # Neutral
    ListingStatus.DRAFT.value: "neutral",
    ListingStatus.ARCHIVED.value: "neutral",
    ItemStatus.NEW.value: "neutral",
    ItemStatus.DRAFT.value: "neutral",
    ItemStatus.ARCHIVED.value: "neutral",
}


def platform_name(platform_key: str | None) -> str:
    """Return user-friendly display name for a marketplace key."""
    if not platform_key:
        return ""
    key = str(platform_key).strip().lower()
    if key in PLATFORM_DISPLAY_NAMES:
        return PLATFORM_DISPLAY_NAMES[key]
    if key in CONNECTOR_MAP:
        return key.replace("_", " ").title()
    logger.warning("Unknown marketplace platform key: %s", platform_key)
    return str(platform_key)


def status_label(status_val: str | None) -> str:
    """Return human-readable Russian label for item, listing, or deal status."""
    if not status_val:
        return ""
    raw = str(status_val).strip()

    if raw in LISTING_STATUS_LABELS_RU:
        return LISTING_STATUS_LABELS_RU[raw]
    if raw in STATUS_LABELS_RU:
        return STATUS_LABELS_RU[raw]
    if raw in DEAL_STATUS_LABELS_RU:
        return DEAL_STATUS_LABELS_RU[raw]

    logger.warning("Unknown status code for presentation: %s", raw)
    return raw


def status_tone(status_val: str | None) -> str:
    """Return badge color tone: success, warning, danger, info, neutral."""
    if not status_val:
        return "neutral"
    raw = str(status_val).strip().upper()
    return STATUS_TONE_MAP.get(raw, "neutral")


def status_hex(level: str) -> str:
    """Return background hex color for legacy test compatibility."""
    colors = {
        "full": "#f0fdf4",
        "view_only": "#fefce8",
        "disabled": "#fef2f2",
        "green": "#f0fdf4",
        "yellow": "#fefce8",
        "red": "#fef2f2",
        "white": "#ffffff",
    }
    return colors.get(str(level).lower(), "#f8fafc")


def _listing_attr(listing: Any, name: str) -> Any:
    if isinstance(listing, dict):
        return listing.get(name)
    return getattr(listing, name, None)


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value.strip():
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def listing_term_ended(listing: Any) -> bool:
    """True when the row is EXPIRED or a placed listing's term is already past."""
    status = str(_listing_attr(listing, "status") or "").strip().upper()
    if status == "EXPIRED":
        return True
    if status not in {"PUBLISHED", "UPDATING", "ACTIVE"}:
        return False
    expires = _as_utc(_listing_attr(listing, "expires_at"))
    return expires is not None and expires < datetime.now(UTC)


def ui_return_url(return_to: str | None, fallback: str, **params: object) -> str:
    """Build a UI redirect with the query on the path and the fragment at the end."""
    base = fallback
    fragment = ""
    if (
        return_to
        and return_to.startswith("/ui/")
        and not return_to.startswith("//")
        and "\\" not in return_to
    ):
        base, _, fragment = return_to.partition("#")
    query = "&".join(f"{key}={quote(str(value), safe='')}" for key, value in params.items())
    if query:
        sep = "&" if "?" in base else "?"
        base = f"{base}{sep}{query}"
    if fragment:
        base = f"{base}#{fragment}"
    return base


def register_ui_filters(env: Any) -> None:
    """Register all presentation filters in the Jinja environment."""
    env.filters["platform_name"] = platform_name
    env.filters["status_label"] = status_label
    env.filters["status_tone"] = status_tone
    env.filters["status_hex"] = status_hex
    env.filters["listing_term_ended"] = listing_term_ended
    env.globals["status_hex"] = status_hex

