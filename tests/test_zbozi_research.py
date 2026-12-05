"""Zboží.cz new offers on the price step (not the listing picker, not buy search)."""

import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from nextlife.connectors.base import ConnectorError, RawListing
from nextlife.connectors.registry import CONNECTOR_MAP
from nextlife.connectors.zbozi import ZboziConnector, parse_zbozi_search
from nextlife.core.config import load_config
from nextlife.services.research_sources import is_new_offer_marketplace
from nextlife.services.sample_filter import is_relevant_sample
from nextlife.services.wizard_search import listing_search_marketplaces, search_across_marketplaces

FIXTURE = Path(__file__).parent / "fixtures" / "zbozi_search_b650.json"


class _Resp:
    def __init__(self, status_code: int, text: str, url: str) -> None:
        self.status_code = status_code
        self.text = text
        self.url = url


class _Client:
    def __init__(self, resp: _Resp) -> None:
        self.resp = resp
        self.urls: list[str] = []

    def get(self, url: str, **kwargs: object) -> _Resp:
        self.urls.append(url)
        return self.resp


def _connector(resp: _Resp) -> tuple[ZboziConnector, _Client]:
    client = _Client(resp)
    return ZboziConnector(load_config().marketplaces["zbozi_cz"], client=client), client


def test_zbozi_config_is_search_only_new_offers() -> None:
    cfg = load_config()
    mp = cfg.marketplaces["zbozi_cz"]
    assert mp.search_mode == "json"
    assert mp.currency == "CZK"
    assert mp.capabilities["search"] is True
    assert mp.capabilities["post"] is False
    assert mp.capabilities["new_offers"] is True
    assert is_new_offer_marketplace(mp)
    assert CONNECTOR_MAP["zbozi_cz"] is ZboziConnector


def test_listing_picker_skips_zbozi_even_if_search_forced_on() -> None:
    cfg = load_config()
    keys = listing_search_marketplaces(cfg, {"zbozi_cz": {"search": True}}, set(CONNECTOR_MAP))
    assert "zbozi_cz" not in keys
    assert "bazos_cz" in keys


def test_search_across_default_does_not_call_zbozi() -> None:
    seen: list[str] = []

    def search_fn(query: str, mp_key: str) -> list[RawListing]:
        seen.append(mp_key)
        return []

    search_across_marketplaces("gigabyte b650", None, search_fn, load_config(), limit=1)
    assert "bazos_cz" in seen
    assert "zbozi_cz" not in seen


def test_parse_live_fixture_uses_min_price_in_czk() -> None:
    payload = FIXTURE.read_text(encoding="utf-8")
    items = parse_zbozi_search(json.loads(payload), "https://www.zbozi.cz")
    assert len(items) == 2
    first = items[0]
    assert first.title == "Gigabyte B650 Eagle AX (B650 EAGLE AX)"
    assert first.price == Decimal("2873.00")
    assert first.currency == "CZK"
    assert first.condition_text == "nové"
    assert first.external_url == "https://www.zbozi.cz/vyrobek/gigabyte-b650-eagle-ax-b650-eagle-ax/"
    assert first.raw["offer_kind"] == "new"
    assert first.raw["product_id"] == "24190172"
    assert first.raw["price_prefix"] == "от"
    assert first.raw["image_url"].startswith("https://")
    assert "click" not in first.raw
    ok, reason = is_relevant_sample("gigabyte b650", first.title, first.price, first.raw["description"])
    assert ok, reason


def test_category_redirect_is_empty_not_an_error() -> None:
    payload = {
        "status": 301,
        "type": "category",
        "redirectUrl": "/telefony-navigace/mobilni-telefony/",
        "searchQuery": "iphone 13",
    }
    assert parse_zbozi_search(payload, "https://www.zbozi.cz") == []


def test_search_reads_fixture_via_client() -> None:
    body = FIXTURE.read_text(encoding="utf-8")
    conn, client = _connector(_Resp(200, body, "https://www.zbozi.cz/api/v2/search?query=x"))
    items = conn.search("gigabyte b650")
    assert len(items) == 2
    assert "query=gigabyte+b650" in client.urls[0]
    assert "limit=5" in client.urls[0]
    assert "disableRedirect" not in client.urls[0]


def test_http_block_is_a_russian_error_with_a_next_step() -> None:
    conn, _client = _connector(_Resp(403, "Checking security", "https://www.zbozi.cz/api/v2/search"))
    with pytest.raises(ConnectorError, match="Повторите «Найти аналоги»"):
        conn.search("gigabyte b650")


def test_html_instead_of_json_is_a_russian_error() -> None:
    conn, _client = _connector(_Resp(200, "<html>Checking security</html>", "https://www.zbozi.cz/api/v2/search"))
    with pytest.raises(ConnectorError, match="страницу вместо списка"):
        conn.search("gigabyte b650")


def test_buy_search_does_not_grow_a_shop_aggregator() -> None:
    text = Path(__file__).parents[1].joinpath("src/nextlife/services/buy.py").read_text(encoding="utf-8")
    assert "zbozi" not in text.lower()


def test_panel_keeps_new_offers_out_of_the_used_range() -> None:
    from nextlife.services.research import build_research_panel

    session = MagicMock()
    item = MagicMock()
    item.code = "130"
    item.title = "RX 7900 XTX"
    item.target_currency = "CZK"

    mock_run = MagicMock()
    mock_run.id = "run-z"
    mock_run.status = "FINISHED"
    mock_run.marketplaces = {"query": "RX 7900 XTX"}
    mock_run.error = {"zbozi_cz": "Zboží.cz не отдал новые предложения (HTTP 403). Повторите."}

    rows = []
    for idx, price in enumerate((10000, 11000, 12000, 13000, 14000, 15000)):
        row = MagicMock()
        row.marketplace_key = "bazos_cz"
        row.title = f"RX 7900 XTX #{idx}"
        row.price = Decimal(price)
        row.currency = "CZK"
        row.external_url = f"https://bazos.cz/{idx}"
        row.raw = {}
        rows.append(row)
    for idx, price in enumerate((40000, 42000)):
        row = MagicMock()
        row.marketplace_key = "zbozi_cz"
        row.title = f"Gigabyte RX 7900 XTX new {idx}"
        row.price = Decimal(price)
        row.currency = "CZK"
        row.external_url = f"https://www.zbozi.cz/vyrobek/{idx}/"
        row.raw = {"offer_kind": "new", "price_prefix": "от", "image_url": "https://img.example/a.jpg"}
        rows.append(row)

    session.execute.return_value.scalars.return_value.first.return_value = mock_run
    session.execute.return_value.scalars.return_value.all.return_value = rows

    config = MagicMock()
    config.app.min_comparables = 5
    zbozi_mp = MagicMock()
    zbozi_mp.capabilities = {"search": True, "new_offers": True}
    config.marketplaces = {"zbozi_cz": zbozi_mp}
    panel = build_research_panel(session, item, config)

    assert panel is not None
    assert "15" in panel["range"]["max"]
    assert "40" not in panel["range"]["max"]
    assert "42" not in panel["range"]["max"]
    used = [link for link in panel["links"] if not link["is_new"]]
    fresh = [link for link in panel["links"] if link["is_new"]]
    assert len(used) == 5
    assert len(fresh) == 2
    assert fresh[0]["price_prefix"] == "от"
    assert fresh[0]["marketplace"] == "zbozi_cz"
    assert panel["source_errors"][0]["marketplace"] == "zbozi_cz"
    assert "Повторите" in panel["source_errors"][0]["message"]


def test_stock_template_labels_new_offer() -> None:
    from starlette.requests import Request

    from nextlife.api.routes import templates

    item = {
        "code": "130",
        "title": "Gigabyte B650",
        "status": "IN_STOCK",
        "status_badge_cls": "badge-ready",
        "target_price": Decimal("2500"),
        "target_currency": "CZK",
        "photos": [],
    }
    research = {
        "status": "FINISHED",
        "total_found": 1,
        "categories": ["Показать все"],
        "query": "gigabyte b650",
        "source_errors": [],
        "links": [
            {
                "marketplace": "zbozi_cz",
                "title": "Gigabyte B650 Eagle AX",
                "url": "https://www.zbozi.cz/vyrobek/gigabyte-b650-eagle-ax/",
                "price": "2873.00",
                "currency": "CZK",
                "image_url": None,
                "category": "Самостоятельный товар",
                "is_auction": False,
                "is_new": True,
                "price_prefix": "от",
            }
        ],
    }
    req = Request({"type": "http", "method": "GET", "path": "/ui/stock/130", "headers": []})
    resp = templates.TemplateResponse(
        request=req,
        name="stock_item.html",
        context={"item": item, "it": item, "research": research, "listings": [], "deal": None, "notice": None, "photos": []},
    )
    body = resp.body.decode("utf-8")
    assert 'data-testid="badge-research-new"' in body
    assert "Новое" in body
    assert "Zboží.cz" in body
    assert "от" in body
    assert "не входят в оценку б/у" in body
