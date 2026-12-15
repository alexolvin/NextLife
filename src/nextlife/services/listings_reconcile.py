"""Reconciliation service for verifying live marketplace listings (TZ §6.1).

Closed-loop feedback protection:
- Fetches verified facts directly from marketplace (price, currency, expires_at, title).
- Reflects real live marketplace data in listing records.

Rule K-1: Module must strictly be <= 400 lines.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from nextlife.core.status import ListingStatus
from nextlife.storage.models import Item, Listing

logger = logging.getLogger(__name__)

_CHECK_FAILED = "Площадка не ответила. Повторите ревизию."
_READ_FAILED = "Не удалось прочитать ответ площадки. Повторите ревизию."
_OPEN_STATUSES = {
    ListingStatus.PUBLISHED.value,
    ListingStatus.UPDATING.value,
    ListingStatus.ON_MODERATION.value,
    "ACTIVE",
}


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _term_past(value: datetime | None, now: datetime) -> bool:
    moment = _as_utc(value)
    return moment is not None and moment < now


def _feedback_error(url: str, message: str) -> dict[str, Any]:
    return {"is_live": False, "error": message, "url": url}


def _aukro_ended(html: str, body_text: str, expires_at: datetime | None, now: datetime) -> bool:
    """Ended only on a past ending time, the end banner, or endingTimeText."""
    if _term_past(expires_at, now):
        return True
    marker = re.search(r'"endingTimeText"\s*:\s*"([^"]*)"', html)
    if marker and "skončila" in marker.group(1).lower():
        return True
    if "nabídka už bohužel skončila" in body_text:
        return True
    return any(
        phrase in body_text
        for phrase in ("tato nabídka skončila", "tento inzerát již není aktivní")
    )


def fetch_marketplace_listing_feedback(
    url: str, marketplace_key: str | None = None
) -> dict[str, Any]:
    """Extract real verified listing attributes directly from live marketplace.

    Returns dict with keys:
      - is_live: bool
      - price: Decimal | None
      - currency: str | None
      - expires_at: datetime | None (UTC)
      - title: str | None
      - verified_at: str (ISO)
      - url: str
    """
    if not url or not url.startswith("http"):
        return {"is_live": False, "url": url}
    try:
        parsed = urlparse(url)
        # Base marketplace root or search results URL is not a listing page
        if not parsed.path or parsed.path.strip("/") in ("", "inzerat", "inzeraty", "vysledky-vyhledavani"):
            return {"is_live": False, "url": url}

        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                )
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=7) as resp:
                if resp.status != 200:
                    return _feedback_error(url, _CHECK_FAILED)
                html = resp.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 410):
                return {"is_live": False, "url": url}
            if exc.code == 403 and ("annonce.cz" in url or marketplace_key == "annonce_cz"):
                from nextlife.connectors.cffi_client import CffiClient

                cffi_resp = CffiClient().get(url)
                if cffi_resp.status_code in (404, 410):
                    return {"is_live": False, "url": url}
                if cffi_resp.status_code != 200:
                    return _feedback_error(url, _CHECK_FAILED)
                html = cffi_resp.text
            else:
                return _feedback_error(url, _CHECK_FAILED)

        is_live = True
        price: Decimal | None = None
        currency: str | None = None
        expires_at: datetime | None = None
        title: str | None = None
        now = datetime.now(UTC)

        lower_html = html.lower()

        # 1. Aukro
        if "aukro.cz" in url or marketplace_key == "aukro_cz":
            body_text = re.sub(
                r"<script\b[^<]*(?:(?!<\/script>)<[^<]*)*<\/script>",
                "",
                html,
                flags=re.IGNORECASE,
            ).lower()
            if "stránka nebyla nalezena" in body_text:
                return {"is_live": False, "url": url}

            m_price = re.search(
                r"\"buyNowPrice\":\s*\{\s*\"amount\":\s*(\d+(?:\.\d+)?),\s*\"currency\":\s*\"([^\"]+)\"",
                html,
            )
            if m_price:
                price = Decimal(m_price.group(1))
                currency = m_price.group(2)
            m_exp = re.search(r"\"endingTime\":\s*\"([^\"]+)\"", html)
            if m_exp:
                try:
                    expires_at = datetime.fromisoformat(m_exp.group(1)).astimezone(UTC)
                except Exception:
                    pass
            m_title = re.search(r"\"name\":\s*\"([^\"]+)\"", html)
            if m_title:
                title = m_title.group(1)
            # Aukro moderation banner: the page exists but the marketplace has
            # not published the offer yet («Nabídka bude během chvíle dostupná»,
            # prod fbc450cd). Not live until the banner is gone.
            if re.search(r"nab\w+dka bude.{0,40}dostupn", body_text):
                return {
                    "is_live": False,
                    "moderation": True,
                    "title": title,
                    "url": url,
                    "verified_at": now.isoformat(),
                }
            if _aukro_ended(html, body_text, expires_at, now):
                return {
                    "is_live": False,
                    "ended": True,
                    "expires_at": expires_at,
                    "title": title,
                    "url": url,
                    "verified_at": now.isoformat(),
                }

        # 2. Bazos (CZ & SK)
        elif "bazos." in url or (marketplace_key and "bazos" in marketplace_key):
            if any(
                x in lower_html
                for x in [
                    "inzerát byl vymazán", "inzerat byl vymazan",
                    "inzerát bol vymazaný", "inzerat bol vymazany",
                    "požadovaný inzerát neexistuje", "inzerát neexistuje",
                    "požadovaný inzerát sa nenašiel", "hledaný inzerát nebyl nalezen",
                    "tento inzerát už nie je aktívny", "inzerát je zmazaný",
                    "chyba 404", "bazar - pc",
                ]
            ):
                return {"is_live": False, "url": url}
            if not any(
                x in lower_html
                for x in [
                    "inzeratydet", "cena:", "popis:", "id inzerátu",
                    "telefón:", "kontaktovať inzerenta", "všetky inzeráty",
                ]
            ):
                return {"is_live": False, "url": url}

            m_price = re.search(r"cena:\s*</td>\s*<td>\s*<b>\s*([\d\s]+)\s*(kč|€|eur)?", lower_html)
            if m_price:
                raw_val = m_price.group(1).replace(" ", "")
                if raw_val.isdigit():
                    price = Decimal(raw_val)
                raw_cur = m_price.group(2)
                currency = "EUR" if raw_cur in ("€", "eur") or "bazos.sk" in url else "CZK"
            m_title = re.search(r"<h1 class=[\"\x27]?nadpis[\"\x27]?>([^<]+)</h1>", html, re.IGNORECASE)
            if m_title:
                title = m_title.group(1).strip()

        # 3. Sbazar
        elif "sbazar.cz" in url or marketplace_key == "sbazar_cz":
            if any(
                x in lower_html
                for x in ["inzerát byl odstraněn", "neexistuje", "nenalezen", "nabídka již není aktivní"]
            ):
                return {"is_live": False, "url": url}

        # 4. Annonce
        elif "annonce.cz" in url or marketplace_key == "annonce_cz":
            dead = ("inzerát nebyl nalezen", "inzerat nebyl nalezen", "inzerát neexistuje", "inzerat neexistuje", "inzerát byl vymazán", "inzerat byl vymazan", "tento inzerát byl stornován", "stránka nebyla nalezena")
            if any(x in lower_html for x in dead):
                return {"is_live": False, "url": url}
            if not any(m in lower_html for m in ('class="sticker"', 'class="mini-sticker"', '"pricespecification"', "mainentity")):
                return {"is_live": False, "url": url}
            m_price = re.search(r'<strong[^>]*class="[^"]*(?:mini-)?sticker[^"]*"[^>]*>(?:\s*<span[^>]*>)?\s*([\d\s\xa0]+)\s*(kč|eur|€)', html, re.IGNORECASE)
            if m_price:
                raw_val = re.sub(r"[\s\xa0]+", "", m_price.group(1))
                if raw_val.isdigit():
                    price = Decimal(raw_val)
                currency = "EUR" if m_price.group(2).lower() in ("eur", "€") else "CZK"

        # Fallbacks (JSON-LD Product / ItemPage -> mainEntity -> Offer)
        if price is None or title is None or expires_at is None:
            for m in re.finditer(r"<script[^>]*type=[\"\x27]application/ld\+json[\"\x27][^>]*>(.*?)</script>", html, re.DOTALL | re.IGNORECASE):
                try:
                    data = json.loads(m.group(1))
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                product = data.get("mainEntity") if data.get("@type") == "ItemPage" and isinstance(data.get("mainEntity"), dict) else data
                if not (isinstance(product, dict) and product.get("@type") == "Product"):
                    continue
                if title is None and product.get("name"):
                    title = str(product["name"])
                offers = product.get("offers")
                if not isinstance(offers, dict):
                    continue
                raw_spec = offers.get("priceSpecification")
                spec: dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}
                raw_price = offers.get("price") if offers.get("price") is not None else spec.get("minPrice")
                if price is None and raw_price is not None:
                    price = Decimal(str(raw_price))
                if currency is None and (offers.get("priceCurrency") or spec.get("priceCurrency")):
                    currency = str(offers.get("priceCurrency") or spec.get("priceCurrency"))
                if expires_at is None and offers.get("validThrough"):
                    try:
                        expires_at = datetime.fromisoformat(str(offers["validThrough"])).astimezone(UTC)
                    except Exception:
                        pass

        if expires_at is not None and _term_past(expires_at, now):
            return {
                "is_live": False,
                "ended": True,
                "expires_at": expires_at,
                "title": title,
                "url": url,
                "verified_at": now.isoformat(),
            }
        return {
            "is_live": is_live,
            "price": price,
            "currency": currency or ("EUR" if "sk" in url else "CZK"),
            "expires_at": expires_at,
            "title": title,
            "verified_at": now.isoformat(),
            "url": url,
        }
    except TimeoutError:
        logger.warning("Marketplace feedback timed out for %s", url)
        return _feedback_error(url, _CHECK_FAILED)
    except urllib.error.URLError:
        logger.warning("Marketplace feedback failed for %s", url)
        return _feedback_error(url, _CHECK_FAILED)
    except Exception:
        logger.warning("Marketplace feedback unreadable for %s", url, exc_info=True)
        return _feedback_error(url, _READ_FAILED)


def check_url_is_live(url: str) -> bool:
    """Probe external marketplace listing URL to determine if it is live.

    A network or parse failure stays "live" so an outage cannot confirm removal.
    A page that reports the offer ended is not live.
    """
    feedback = fetch_marketplace_listing_feedback(url)
    if feedback.get("error"):
        return True
    return bool(feedback.get("is_live", False))


def reconcile_listings_with_marketplaces(
    session: Session, item_code: str | None = None
) -> dict[str, int]:
    """Scan listings with external URLs and reconcile attributes with live marketplace feedback."""
    now = datetime.now(UTC)
    stmt = (
        select(Listing)
        .join(Item, Item.code == Listing.item_code)
        .where(Item.status != "DELETED")
    )
    if item_code:
        stmt = stmt.where(Listing.item_code == item_code)

    listings = session.scalars(stmt).all()
    checked = 0
    live_count = 0
    expired_count = 0
    failed_count = 0
    archived_count = 0

    for row in listings:
        if not row.external_url:
            # Placed row with no marketplace address cannot be verified live.
            if row.status in (ListingStatus.PUBLISHED.value, "ACTIVE"):
                row.status = ListingStatus.ARCHIVED.value
                row.archived_at = now
                archived_count += 1
            continue

        checked += 1
        feedback = fetch_marketplace_listing_feedback(row.external_url, row.marketplace_key)
        if feedback.get("error"):
            row.last_error_text = str(feedback["error"])
            row.last_error_hint = "Повторите ревизию площадок."
            failed_count += 1
            continue

        parsed_expiry = feedback.get("expires_at")
        confirmed_end = bool(feedback.get("ended")) or _term_past(parsed_expiry, now)
        if feedback.get("is_live") and not confirmed_end:
            row.status = ListingStatus.PUBLISHED.value
            row.last_seen_at = now
            if not row.published_at:
                row.published_at = now
            if not row.first_published_at:
                row.first_published_at = now
            row.last_error_text = None
            row.last_error_hint = None

            if feedback.get("price") is not None:
                row.price = Decimal(str(feedback["price"]))
                row.price_base = row.price
            if feedback.get("currency"):
                row.currency = feedback["currency"]
            if parsed_expiry:
                row.expires_at = parsed_expiry

            evidence = dict(row.publish_evidence or {})
            evidence["marketplace_feedback"] = {
                "verified": True,
                "verified_at": now.isoformat(),
                "price": float(feedback["price"]) if feedback.get("price") is not None else None,
                "currency": feedback.get("currency") or row.currency,
                "expires_at": parsed_expiry.isoformat() if parsed_expiry else (row.expires_at.isoformat() if row.expires_at else None),
                "title": feedback.get("title") or row.title,
                "url": row.external_url,
            }
            row.publish_evidence = evidence
            live_count += 1
            continue

        if confirmed_end and row.status in _OPEN_STATUSES | {ListingStatus.EXPIRED.value}:
            if row.status in _OPEN_STATUSES:
                row.status = ListingStatus.EXPIRED.value
            if parsed_expiry:
                row.expires_at = parsed_expiry
            row.last_seen_at = now
            row.last_error_text = None
            row.last_error_hint = None
            evidence = dict(row.publish_evidence or {})
            kept_expiry = parsed_expiry or row.expires_at
            evidence["marketplace_feedback"] = {
                "verified": False,
                "ended": True,
                "verified_at": now.isoformat(),
                "expires_at": kept_expiry.isoformat() if kept_expiry else None,
                "title": feedback.get("title") or row.title,
                "url": row.external_url,
            }
            row.publish_evidence = evidence
            expired_count += 1
        elif row.status in (ListingStatus.PUBLISHED.value, "ACTIVE"):
            row.status = ListingStatus.ARCHIVED.value
            row.archived_at = now
            archived_count += 1

    session.flush()
    return {
        "checked": checked,
        "live": live_count,
        "active": live_count,
        "expired": expired_count,
        "failed": failed_count,
        "archived": archived_count,
    }
