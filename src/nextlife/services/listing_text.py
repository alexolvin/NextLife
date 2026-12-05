"""Full listing text and stable marketplace ids for buy-search.

Descriptions come from the listing page, not from the search-card title.
A marketplace that does not expose the text yields None.
"""

from __future__ import annotations

import json
import logging
import re
from urllib.parse import urlsplit

logger = logging.getLogger("nextlife.listing_text")

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
_MAX_DESCRIPTION_CHARS = 20000


def extract_listing_id(marketplace_key: str, external_url: str) -> str | None:
    """Stable id from a listing URL.

    Vinted keeps only the number in ``/items/<id>-<slug>`` — the slug changes.
    Bazoš and Sbazar use the number in ``/inzerat/<id>``. Aukro uses the
    trailing numeric id. A bare hash is used when that is all the URL has.
    """
    if not external_url:
        return None
    path = urlsplit(external_url).path or ""
    key = (marketplace_key or "").strip().lower()

    if key == "vinted":
        return _first(r"/items/(\d+)", path)
    if key.startswith("bazos") or key == "sbazar_cz":
        return _first(r"/inzerat/(\d+)", path)
    if key in {"aukro", "aukro_cz"}:
        return _first(r"-(\d+)$", path.rstrip("/")) or _first(r"/(\d+)$", path.rstrip("/"))

    return (
        _first(r"/items/(\d+)", path)
        or _first(r"/inzerat/(\d+)", path)
        or _first(r"-(\d+)$", path.rstrip("/"))
        or _first(r"/([a-f0-9]{16,})$", path.rstrip("/"))
    )


def fetch_listing_text(
    url: str,
    timeout: float = 8.0,
    marketplace_key: str | None = None,
) -> str | None:
    """Download one listing page and return its text, or None."""
    if not url or not url.startswith("http"):
        return None
    try:
        html = _download(url, timeout)
    except Exception as exc:
        logger.info("listing text fetch failed for %s: %s", url, exc)
        return None
    if not html:
        return None
    return parse_listing_html(url, html, marketplace_key)


def parse_listing_html(
    url: str,
    html: str,
    marketplace_key: str | None = None,
) -> str | None:
    """Pull the listing body out of an already downloaded page."""
    if not html:
        return None
    host = (urlsplit(url).netloc or "").lower()
    key = (marketplace_key or "").strip().lower()

    if "bazos." in host or key.startswith("bazos"):
        text = _element_text(html, ".popisdetail")
        if text:
            return _clip(text)

    if "vinted." in host or key == "vinted":
        from nextlife.connectors.vinted import parse_vinted_item_description

        return _clip(parse_vinted_item_description(html))

    return _clip(_jsonld_product_description(html) or _element_text(html, "[itemprop='description']"))


def _first(pattern: str, text: str) -> str | None:
    match = re.search(pattern, text, re.IGNORECASE)
    return match.group(1) if match else None


def _clip(text: str | None) -> str | None:
    if not text:
        return None
    clean = text.strip()
    if not clean:
        return None
    if len(clean) > _MAX_DESCRIPTION_CHARS:
        return clean[:_MAX_DESCRIPTION_CHARS].rstrip()
    return clean


def _element_text(html: str, selector: str) -> str | None:
    from bs4 import BeautifulSoup

    node = BeautifulSoup(html, "html.parser").select_one(selector)
    if node is None:
        return None
    text = node.get_text("\n", strip=True)
    return text.strip() or None


def _jsonld_product_description(html: str) -> str | None:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for el in soup.select("script[type='application/ld+json']"):
        raw = (el.string or el.get_text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        text = _walk_product(data)
        if text:
            return text
    return None


def _walk_product(data: object) -> str | None:
    if isinstance(data, list):
        for item in data:
            found = _walk_product(item)
            if found:
                return found
        return None
    if not isinstance(data, dict):
        return None
    graph = data.get("@graph")
    if isinstance(graph, list):
        found = _walk_product(graph)
        if found:
            return found
    kind = data.get("@type")
    kinds = kind if isinstance(kind, list) else [kind]
    if "Product" in kinds:
        text = data.get("description")
        if isinstance(text, str) and text.strip():
            return text.strip()
    return None


def _download(url: str, timeout: float) -> str:
    headers = {
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "cs-CZ,cs;q=0.9,en;q=0.8",
    }
    try:
        from curl_cffi import requests as cffi_requests

        resp = cffi_requests.get(url, headers=headers, impersonate="chrome120", timeout=timeout)
        if getattr(resp, "status_code", None) == 200 and resp.text:
            return str(resp.text)
    except Exception as exc:
        logger.debug("curl_cffi listing fetch failed: %s", exc)

    import httpx

    resp2 = httpx.get(url, headers=headers, timeout=timeout, follow_redirects=True)
    if resp2.status_code != 200:
        return ""
    return resp2.text
