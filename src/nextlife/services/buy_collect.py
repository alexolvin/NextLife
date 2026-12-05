"""Turn connector search hits into buy candidates, with the listing text.

Rule K-1: Module must strictly be <= 400 lines.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from nextlife.services.listing_text import fetch_listing_text
from nextlife.services.search_query_parser import ParsedQuery, matches_query_tags

logger = logging.getLogger("nextlife.buy")

_FETCH_LIMIT = 40
_FETCH_WORKERS = 8
_FETCH_TIMEOUT = 8.0


def collect_marketplace_candidates(
    raws: list[Any],
    marketplace_key: str,
    parsed: ParsedQuery,
) -> list[dict[str, Any]]:
    """Keep priced hits whose title or full listing text matches the query.

    The required ``+`` term is checked only after the listing page is read.
    A title-only pre-filter would drop a part whose model number is in the
    body (the case the description field exists for).
    """
    pool = [row for row in raws if getattr(row, "price", None) and row.price > 0][:_FETCH_LIMIT]
    descriptions = _fetch_descriptions(pool, marketplace_key)
    found: list[dict[str, Any]] = []
    with_text = 0
    for row in pool:
        url = str(getattr(row, "external_url", "") or "")
        page_text = descriptions.get(url) or ""
        raw = getattr(row, "raw", None) or {}
        tag_text = page_text or str(raw.get("description") or "")
        title = str(getattr(row, "title", "") or "")
        if not matches_query_tags(title, tag_text, parsed):
            continue
        if page_text:
            with_text += 1
        found.append(
            {
                "title": title,
                "price": row.price,
                "mp": marketplace_key,
                "url": url,
                "id": str(raw.get("external_id") or raw.get("item_id") or ""),
                "photo": str(raw.get("image_url") or ""),
                "desc": page_text or None,
            }
        )
        if len(found) >= _FETCH_LIMIT:
            break
    logger.info(
        "buy %s: %d hits, %d kept, %d with description",
        marketplace_key,
        len(pool),
        len(found),
        with_text,
    )
    return found


def _fetch_descriptions(rows: list[Any], marketplace_key: str) -> dict[str, str]:
    urls = []
    seen: set[str] = set()
    for row in rows:
        url = str(getattr(row, "external_url", "") or "")
        if url.startswith("http") and url not in seen:
            seen.add(url)
            urls.append(url)
    if not urls:
        return {}

    def _one(url: str) -> tuple[str, str]:
        text = fetch_listing_text(url, timeout=_FETCH_TIMEOUT, marketplace_key=marketplace_key)
        return url, text or ""

    with ThreadPoolExecutor(max_workers=_FETCH_WORKERS) as pool:
        pairs = list(pool.map(_one, urls))
    return dict(pairs)
