"""Listing text on buy candidates, and hiding a listing for 90 days."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from nextlife.api.main import create_app
from nextlife.core.secrets import resolve_secret
from nextlife.connectors.base import RawListing
from nextlife.connectors.vinted import parse_vinted_item_description
from nextlife.services.buy import create_buy_search, format_candidates
from nextlife.services.buy_collect import collect_marketplace_candidates
from nextlife.services.hidden_listings import (
    hide_url,
    present_candidates,
    purge_expired_hidden_listings,
)
from nextlife.services.listing_text import extract_listing_id, parse_listing_html
from nextlife.services.search_query_parser import parse_search_query
from nextlife.storage.db import get_db_session
from nextlife.storage.models import BuyCandidate, BuyRequest, HiddenListing


VINTED_A = "https://www.vinted.cz/items/10941150983-gigabyte-b650"
VINTED_B = "https://www.vinted.cz/items/10941150983-other-slug"
BAZOS_URL = "https://pc.bazos.cz/inzerat/226904062/gskill-trident.php"


@pytest.fixture(autouse=True)
def _clean_hidden_rows() -> None:
    with get_db_session() as session:
        session.query(HiddenListing).delete()
        session.commit()
    yield
    with get_db_session() as session:
        session.query(HiddenListing).delete()
        session.commit()


def test_extract_listing_id_ignores_vinted_slug() -> None:
    assert extract_listing_id("vinted", VINTED_A) == "10941150983"
    assert extract_listing_id("vinted", VINTED_B) == "10941150983"
    assert extract_listing_id("bazos_cz", BAZOS_URL) == "226904062"
    assert extract_listing_id(
        "sbazar_cz",
        "https://www.sbazar.cz/inzerat/213556594-stolni-pila",
    ) == "213556594"
    assert extract_listing_id(
        "aukro_cz",
        "https://aukro.cz/zakladni-deska-gigabyte-x570-88442211",
    ) == "88442211"
    assert extract_listing_id("vinted", "https://www.vinted.cz/catalog?search_text=x") is None


def test_parse_bazos_and_vinted_descriptions() -> None:
    bazos_html = "<html><body><div class=popisdetail>Prodám zdroj 650W, ne desku.</div></body></html>"
    assert parse_listing_html(BAZOS_URL, bazos_html, "bazos_cz") == "Prodám zdroj 650W, ne desku."

    payload = {
        "@type": "Product",
        "name": "gigabyte b650",
        "description": "Ve skutečnosti zdroj, ne základní deska.",
    }
    vinted_html = (
        "<html><head><script type=\"application/ld+json\">"
        + json.dumps(payload)
        + "</script></head></html>"
    )
    assert parse_vinted_item_description(vinted_html) == "Ve skutečnosti zdroj, ne základní deska."
    assert parse_listing_html(VINTED_A, vinted_html, "vinted") == (
        "Ve skutečnosti zdroj, ne základní deska."
    )
    assert parse_listing_html("https://example.com/x", "<html><title>gigabyte b650</title></html>") is None


def test_collect_keeps_body_match_and_stores_text(monkeypatch) -> None:
    def fake_fetch(url: str, timeout: float = 8.0, marketplace_key: str | None = None) -> str:
        return "Komplet obsahuje desku Gigabyte X570 a zdroj."

    monkeypatch.setattr("nextlife.services.buy_collect.fetch_listing_text", fake_fetch)
    raw = RawListing(
        title="gigabyte b650",
        price=Decimal("900"),
        currency="CZK",
        external_url=VINTED_A,
        condition_text="použité",
        posted_at=None,
        raw={"external_id": "10941150983"},
    )
    parsed = parse_search_query("+X570")
    found = collect_marketplace_candidates([raw], "vinted", parsed)
    assert len(found) == 1
    assert found[0]["desc"] == "Komplet obsahuje desku Gigabyte X570 a zdroj."


def test_search_persists_description_original(monkeypatch) -> None:
    class FakeConnector:
        def search(self, query: str) -> list:
            return []

    monkeypatch.setattr(
        "nextlife.connectors.registry.get_connector",
        lambda *args, **kwargs: FakeConnector(),
    )

    def fake_collect(raws, marketplace_key, parsed):
        if marketplace_key != "vinted":
            return []
        return [{
            "title": "gigabyte b650",
            "price": Decimal("900"),
            "mp": marketplace_key,
            "url": VINTED_A,
            "id": "10941150983",
            "photo": "",
            "desc": "Ve skutečnosti zdroj.",
        }]

    monkeypatch.setattr(
        "nextlife.services.buy_collect.collect_marketplace_candidates",
        fake_collect,
    )
    with get_db_session() as session:
        req = create_buy_search(session, query="+X570", currency="CZK")
        session.commit()
        rows = format_candidates(list(req.candidates))
    assert rows
    assert rows[0]["description_original"] == "Ve skutečnosti zdroj."
    assert "title_original" in rows[0]


def test_format_description_is_null_when_missing() -> None:
    cand = BuyCandidate(
        id="c-empty",
        request_id="r-empty",
        marketplace_key="bazos_cz",
        external_url=BAZOS_URL,
        price=Decimal("100"),
        currency="CZK",
        price_base=Decimal("100"),
        verdict={"title_original": "Bez textu", "title_ru": "Bez textu"},
    )
    row = format_candidates([cand])[0]
    assert "description_original" in row
    assert row["description_original"] is None


def _request_with_candidate(session, url: str, marketplace_key: str, description: str) -> tuple[str, str]:
    req = BuyRequest(
        id=str(uuid.uuid4()),
        query="+X570",
        budget=Decimal("0.00"),
        currency="CZK",
        status="COMPLETED",
    )
    session.add(req)
    session.flush()
    cand = BuyCandidate(
        id=str(uuid.uuid4()),
        request_id=req.id,
        marketplace_key=marketplace_key,
        external_url=url,
        external_id=extract_listing_id(marketplace_key, url),
        price=Decimal("1000"),
        currency="CZK",
        price_base=Decimal("1000"),
        verdict=json.dumps(
            {
                "title_original": "gigabyte b650",
                "title_ru": "gigabyte b650",
                "description_original": description,
                "condition": "used",
                "offer_type": "single",
                "total_price": "1000",
            },
            ensure_ascii=False,
        ),
    )
    session.add(cand)
    session.flush()
    return req.id, cand.id


def test_hide_is_idempotent_and_filters_by_stable_id() -> None:
    with get_db_session() as session:
        _req_id, cand_id = _request_with_candidate(
            session, VINTED_A, "vinted", "Text inzerátu o zdroji."
        )
        session.commit()

        first, already = hide_url(
            session,
            marketplace_key="vinted",
            external_url=VINTED_A,
            title="gigabyte b650",
            reason="zdroj",
        )
        session.commit()
        assert already is False
        hidden_id = first.id
        first.created_at = datetime.now(UTC) - timedelta(days=10)
        session.commit()

        again, already2 = hide_url(
            session,
            marketplace_key="Vinted",
            external_url=VINTED_B,
            title="nový slug",
            reason=None,
        )
        session.commit()
        assert already2 is True
        assert again.id == hidden_id
        assert session.query(HiddenListing).count() == 1
        assert again.created_at < datetime.now(UTC) - timedelta(days=9)
        assert again.reason == "zdroj"

        rows = present_candidates(session, session.query(BuyCandidate).filter(BuyCandidate.id == cand_id).all())
        assert all(row["id"] != cand_id for row in rows)

        from nextlife.services.hidden_listings import restore_hidden
        restore_hidden(session, hidden_id)
        session.commit()
        visible = present_candidates(session, session.query(BuyCandidate).all())
        assert any(row["id"] == cand_id for row in visible)


def test_purge_removes_only_rows_older_than_90_days() -> None:
    now = datetime.now(UTC)
    with get_db_session() as session:
        old = HiddenListing(
            id=str(uuid.uuid4()),
            marketplace_key="bazos_cz",
            listing_id="111",
            external_url="https://pc.bazos.cz/inzerat/111/old.php",
            title="staré",
            created_at=now - timedelta(days=91),
        )
        fresh = HiddenListing(
            id=str(uuid.uuid4()),
            marketplace_key="bazos_cz",
            listing_id="222",
            external_url="https://pc.bazos.cz/inzerat/222/new.php",
            title="свежее",
            created_at=now - timedelta(days=10),
        )
        session.add(old)
        session.add(fresh)
        session.commit()
        removed = purge_expired_hidden_listings(session, now=now)
        session.commit()
        assert removed == 1
        left = session.query(HiddenListing).all()
        assert [row.listing_id for row in left] == ["222"]


def test_openclaw_hide_api_roundtrip() -> None:
    client = TestClient(create_app())
    headers = {"Authorization": "Bearer " + __import__("os").environ["NEXTLIFE_OPENCLAW_TOKEN"]}
    with get_db_session() as session:
        req_id, cand_id = _request_with_candidate(
            session, VINTED_A, "vinted", "Plný text nabídky X570."
        )
        session.commit()

    web_headers = {"Authorization": f"Bearer {resolve_secret('NEXTLIFE_WEB_TOKEN')}"}
    visible = client.get(f"/ui/buy?request_id={req_id}", headers=web_headers)
    assert visible.status_code == 200, visible.text
    assert "Plný text nabídky X570." in visible.text
    assert 'data-testid="candidate-description"' in visible.text
    assert 'data-testid="btn-hide-candidate"' in visible.text

    hidden = client.post(f"/api/oc/buy/candidates/{cand_id}/hide", json={"reason": "ne"}, headers=headers)
    assert hidden.status_code == 200, hidden.text
    body = hidden.json()
    assert body["listing_id"] == "10941150983"
    assert body["already_hidden"] is False
    hidden_id = body["id"]

    again = client.post(
        "/api/oc/buy/hide",
        json={"marketplace_key": "vinted", "external_url": VINTED_B},
        headers=headers,
    )
    assert again.status_code == 200, again.text
    assert again.json()["id"] == hidden_id
    assert again.json()["already_hidden"] is True

    listed = client.get("/api/oc/buy/hidden", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["count"] == 1

    results = client.get(f"/api/oc/buy/results/{req_id}", headers=headers)
    assert results.status_code == 200
    payload = results.json()
    assert payload["candidates"] == []
    by_alias = client.get(f"/api/oc/buy/{req_id}", headers=headers)
    assert by_alias.json()["candidates"] == []

    page = client.get(f"/ui/buy?request_id={req_id}", headers=web_headers)
    assert page.status_code == 200
    assert "Plný text nabídky X570." not in page.text
    assert 'data-testid="hidden-listings"' in page.text
    assert "10941150983" in page.text

    restored = client.delete(f"/api/oc/buy/hidden/{hidden_id}", headers=headers)
    assert restored.status_code == 200
    back = client.get(f"/api/oc/buy/results/{req_id}", headers=headers).json()
    assert len(back["candidates"]) == 1
    assert back["candidates"][0]["description_original"] == "Plný text nabídky X570."

    missing = client.post("/api/oc/buy/candidates/no-such/hide", json={}, headers=headers)
    assert missing.status_code == 404
    bad = client.post(
        "/api/oc/buy/hide",
        json={"marketplace_key": "vinted", "external_url": "https://www.vinted.cz/catalog"},
        headers=headers,
    )
    assert bad.status_code == 400
