"""Zboží.cz connector: new-offer prices for the listing price step.

Search calls the site's public JSON API (no account, no partner key):

    GET https://www.zbozi.cz/api/v2/search?query=...&limit=5  # allow-hardcode

Live-verified 2026-11-28 with plain HTTP (httpx and curl_cffi both returned
200 application/json). A product hit looks like::

    {"status": 200, "type": "product", "documents": [{"product": {
        "displayName": "...", "minPrice": 287300, "url": "/vyrobek/..."}}]}

``minPrice`` / ``medianPrice`` / ``maxPrice`` are integer haléře (1/100 CZK).
The card price is ``minPrice / 100`` — the shop floor («cena od»).

A broad query can answer HTTP 200 with ``status`` 301, ``type`` category and
``redirectUrl`` instead of ``documents`` (seen for «iphone 13»). That is an
empty result. ``disableRedirect`` is not a valid parameter (HTTP 400).
"""

from __future__ import annotations

import json
import urllib.parse
from decimal import Decimal
from typing import Any

from nextlife.connectors.base import (
    BaseConnector,
    ConnectorError,
    RawListing,
    SearchProbe,
)

SEARCH_PATH = "/api/v2/search"
RESULT_LIMIT = 5
_HALERE = Decimal(100)
_MAX_DESCRIPTION = 500


def _money(value: Any) -> Decimal | None:
    """Haléře integer → CZK. None when the value is missing or not positive."""
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = (Decimal(str(value)) / _HALERE).quantize(Decimal("0.01"))
    except Exception:
        return None
    if amount <= 0:
        return None
    return amount


def _loads(text: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def parse_zbozi_search(payload: dict[str, Any], base_url: str) -> list[RawListing]:
    """Map one ``/api/v2/search`` body to listings. Category redirects → []."""
    kind = payload.get("type")
    status = payload.get("status")
    if kind == "category" or status == 301 or payload.get("redirectUrl"):
        return []
    documents = payload.get("documents")
    if not isinstance(documents, list):
        return []

    base = base_url.rstrip("/")
    items: list[RawListing] = []
    for wrap in documents:
        product = wrap.get("product") if isinstance(wrap, dict) else None
        if not isinstance(product, dict):
            continue
        title = str(product.get("displayName") or "").strip()
        price = _money(product.get("minPrice"))
        path = str(product.get("url") or "").strip()
        if not title or price is None or not path:
            continue
        if path.startswith("http://") or path.startswith("https://"):
            external_url = path
        else:
            external_url = f"{base}/{path.lstrip('/')}"
        description = str(product.get("description") or "").strip()
        if len(description) > _MAX_DESCRIPTION:
            description = description[:_MAX_DESCRIPTION]
        image = product.get("image")
        items.append(
            RawListing(
                title=title,
                price=price,
                currency="CZK",
                external_url=external_url,
                condition_text="nové",
                posted_at=None,
                raw={
                    "offer_kind": "new",
                    "product_id": str(product.get("id") or ""),
                    "shop_count": product.get("shopCount"),
                    "min_price_halere": product.get("minPrice"),
                    "median_price_halere": product.get("medianPrice"),
                    "max_price_halere": product.get("maxPrice"),
                    "image_url": image if isinstance(image, str) else "",
                    "description": description,
                    "price_prefix": "от",
                },
            )
        )
    return items


def _http_message(status: int | None) -> str:
    return (
        f"Zboží.cz не отдал новые предложения (HTTP {status}). "
        "Повторите «Найти аналоги» через минуту. "
        "Цены б/у с досок объявлений при этом сохраняются."
    )


def _network_message() -> str:
    return (
        "Zboží.cz сейчас не отвечает, новые предложения не загрузились. "
        "Проверьте сеть и повторите «Найти аналоги» через минуту. "
        "Цены б/у с досок объявлений при этом сохраняются."
    )


def _not_json_message() -> str:
    return (
        "Zboží.cz вернул страницу вместо списка товаров. "
        "Повторите «Найти аналоги» через минуту. "
        "Если так и останется, откройте zbozi.cz в браузере и проверьте поиск по модели. "
        "Цены б/у с досок объявлений при этом сохраняются."
    )


def _bad_status_message(payload: dict[str, Any]) -> str:
    code = payload.get("status")
    detail = str(payload.get("statusMessage") or "").strip()
    extra = f", {detail}" if detail else ""
    return (
        f"Zboží.cz не принял запрос новых предложений (код {code}{extra}). "
        "Сократите запрос до названия модели и повторите «Найти аналоги». "
        "Цены б/у с досок объявлений при этом сохраняются."
    )


class ZboziConnector(BaseConnector):
    """Search-only connector for new offers on Zboží.cz."""

    def _search_url(self, query: str) -> str:
        params = urllib.parse.urlencode({"query": query.strip(), "limit": str(RESULT_LIMIT)})
        return f"{self.config.base_url.rstrip('/')}{SEARCH_PATH}?{params}"

    def probe_search(self, query: str) -> SearchProbe:
        """Live probe of ``/api/v2/search``. Does not raise."""
        self.check_capability("search")
        url = self._search_url(query)
        final_url = url
        text = ""
        status: int | None = None
        network_error: str | None = None
        try:
            resp = self.client.get(
                url,
                headers={
                    "Accept": "application/json",
                    "Accept-Language": "cs-CZ,cs;q=0.9",
                    "Referer": f"{self.config.base_url.rstrip('/')}/",
                },
            )
            final_url = str(getattr(resp, "url", url))
            status = resp.status_code
            text = resp.text or ""
        except Exception as exc:
            network_error = f"{type(exc).__name__}: {exc}"

        items: list[RawListing] = []
        matched = 0
        payload = _loads(text) if status == 200 and text else None
        if payload is not None:
            documents = payload.get("documents")
            matched = len(documents) if isinstance(documents, list) else 0
            items = parse_zbozi_search(payload, self.config.base_url)
        return SearchProbe(
            http_status=status,
            requested_url=url,
            final_url=final_url,
            raw_text=text,
            items=items,
            matched=matched,
            network_error=network_error,
            date_absent_on_site=True,
        )

    def search(self, query: str) -> list[RawListing]:
        """New-offer hits for one query. Category redirect → empty list."""
        self.check_capability("search")
        if not (query or "").strip():
            return []
        probe = self.probe_search(query)
        if probe.network_error:
            raise ConnectorError(_network_message())
        if probe.http_status != 200:
            raise ConnectorError(_http_message(probe.http_status))
        payload = _loads(probe.raw_text)
        if payload is None:
            raise ConnectorError(_not_json_message())
        status = payload.get("status")
        has_docs = isinstance(payload.get("documents"), list)
        if status not in (200, 301) and not has_docs:
            raise ConnectorError(_bad_status_message(payload))
        return list(probe.items)

    def search_with_json(self, json_fixture: str) -> list[RawListing]:
        """Parse a recorded ``/api/v2/search`` body (tests, no network)."""
        payload = _loads(json_fixture)
        if payload is None:
            raise ConnectorError(_not_json_message())
        return parse_zbozi_search(payload, self.config.base_url)
