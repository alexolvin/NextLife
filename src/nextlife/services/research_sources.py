"""Collect comparable listings for the price step.

Used classifieds and new-offer aggregators are queried separately. A long
title that already hits Bazoš does not stop the aggregator from trying a
shorter model query. New-offer rows stay labeled (``offer_kind=new``) and
are not dropped when the panel keeps only a few used links.
"""

from __future__ import annotations

import re
from typing import Any

from nextlife.connectors.base import RawListing
from nextlife.core.config import ConfigBundle
from nextlife.services.search_query_parser import ParsedQuery


def _caps(mp_cfg: Any) -> dict[str, Any]:
    caps = getattr(mp_cfg, "capabilities", {}) or {}
    return caps if isinstance(caps, dict) else {}


def is_new_offer_marketplace(mp_cfg: Any) -> bool:
    """True for shop aggregators that feed the price step only."""
    return bool(_caps(mp_cfg).get("new_offers"))


def is_new_offer(raw: dict[str, Any] | None) -> bool:
    return isinstance(raw, dict) and raw.get("offer_kind") == "new"


def pick_visible_links(
    links: list[dict[str, Any]],
    *,
    used_limit: int = 5,
    new_limit: int = 5,
) -> list[dict[str, Any]]:
    """Keep a short used sample and do not drop labeled new-offer rows."""
    used = [link for link in links if not link.get("is_new")]
    fresh = [link for link in links if link.get("is_new")]
    return used[:used_limit] + fresh[:new_limit]


def extract_search_candidates(title: str) -> list[str]:
    """Поисковые кандидаты от более точных к кратким."""
    title = title.strip()
    if not title:
        return []
    candidates = [title]

    cleaned = re.sub(r"\b\d+\s*(?:GB|TB|MB|G|M)\b", "", title, flags=re.IGNORECASE).strip()
    noise = r"\b(?:TUF|Gaming|OC|Edition|Series|Ultra|Strix|Pulse|Nitro|Windforce|Ventus)\b"
    core = re.sub(noise, "", cleaned, flags=re.IGNORECASE)
    core = re.sub(r"\s+", " ", core).strip()
    if core and core not in candidates:
        candidates.append(core)

    model_patterns = [
        r"(?:Radeon\s+)?RX\s*\d{3,4}(?:\s*(?:XTX|XT|GRE))?",
        r"(?:GeForce\s+)?RTX\s*\d{3,4}(?:\s*(?:Ti|SUPER))?",
        r"(?:GeForce\s+)?GTX\s*\d{3,4}(?:\s*Ti)?",
        r"(?:Core\s+)?i[3579][-\s]\d{4,5}[A-Z]*",
        r"Ryzen\s+[3579]\s+\d{4,5}[A-Z]*",
        r"iPhone\s+\d{1,2}(?:\s*(?:Pro\s*Max|Pro|Plus|Mini))?",
        r"PlayStation\s*\d|PS[45]",
    ]
    for pat in model_patterns:
        match = re.search(pat, title, re.IGNORECASE)
        if match:
            found = match.group(0).strip()
            if found and found not in candidates:
                candidates.append(found)
            unbranded = re.sub(r"^(?:Radeon|GeForce|Core)\s+", "", found, flags=re.IGNORECASE).strip()
            if unbranded and unbranded not in candidates:
                candidates.append(unbranded)

    words = [word for word in title.split() if len(word) > 1]
    if len(words) > 3:
        short = " ".join(words[-3:])
        if short not in candidates:
            candidates.append(short)

    return candidates


def _accept(
    candidate_q: str,
    items: list[tuple[str, RawListing]],
    parsed: ParsedQuery,
) -> list[tuple[str, RawListing]]:
    from nextlife.services.sample_filter import is_relevant_sample
    from nextlife.services.search_query_parser import matches_query_tags

    if items and parsed.has_tags:
        items = [
            (mp_key, item)
            for mp_key, item in items
            if matches_query_tags(
                item.title,
                str((item.raw or {}).get("description") or item.condition_text or ""),
                parsed,
            )
        ]
    return [
        (mp_key, item)
        for mp_key, item in items
        if is_relevant_sample(
            candidate_q,
            item.title,
            item.price,
            str((item.raw or {}).get("description") or item.condition_text or ""),
        )[0]
    ]


def _search_market(
    mp_key: str,
    config: ConfigBundle,
    candidate_q: str,
) -> tuple[list[tuple[str, RawListing]], str | None]:
    from nextlife.connectors.registry import get_connector

    try:
        connector = get_connector(mp_key, config)
        found = [(mp_key, item) for item in connector.search(candidate_q)[:5]]
        return found, None
    except Exception as exc:
        return [], str(exc)


def _gather(
    keys: list[str],
    config: ConfigBundle,
    candidates: list[str],
    parsed: ParsedQuery,
    errors: dict[str, str],
) -> tuple[list[tuple[str, RawListing]], str | None]:
    for candidate_q in candidates:
        batch: list[tuple[str, RawListing]] = []
        for mp_key in keys:
            found, err = _search_market(mp_key, config, candidate_q)
            if err:
                errors[mp_key] = err
            batch.extend(found)
        accepted = _accept(candidate_q, batch, parsed)
        if accepted:
            return accepted, candidate_q
    return [], None


def collect_research_listings(
    config: ConfigBundle,
    query: str,
    parsed: ParsedQuery,
) -> tuple[list[tuple[str, RawListing]], str, dict[str, str]]:
    """Used comps first, then new-offer aggregators on their own query walk."""
    search_q = parsed.marketplace_query if parsed.has_tags else query.strip()
    candidates = [search_q] if search_q else [query.strip()]
    for cand in extract_search_candidates(search_q or query):
        if cand not in candidates:
            candidates.append(cand)

    used_keys: list[str] = []
    new_keys: list[str] = []
    for mp_key, mp_cfg in config.marketplaces.items():
        if not _caps(mp_cfg).get("search", False):
            continue
        if is_new_offer_marketplace(mp_cfg):
            new_keys.append(mp_key)
        else:
            used_keys.append(mp_key)

    errors: dict[str, str] = {}
    raw_items, effective = _gather(used_keys, config, candidates, parsed, errors)
    new_items, new_query = _gather(new_keys, config, candidates, parsed, errors)
    raw_items.extend(new_items)
    if not effective:
        effective = new_query
    return raw_items, effective or query.strip(), errors
