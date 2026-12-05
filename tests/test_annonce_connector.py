"""Annonce.cz connector tests (TZ M1 A.4, «подключение по шаблону Bazoš»).

Live evidence 2026-10-04: .agent/reports/m1/probes/2026-10-04/
annonce_cz_search_notebook.html (fixture: tests/fixtures/annonce_sample.html —
20 cards, 14 с ценой; вакансии/запросы без price-sticker пропускаются;
дата .ad-date в формате «29. 9. 2026» — пробел после каждой точки).
"""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from nextlife.comms.outgoing_filter import InternalFieldLeakageError
from nextlife.connectors.annonce import AnnonceConnector
from nextlife.connectors.base import CapabilityNotSupported
from nextlife.core.config import load_config


@pytest.fixture
def annonce_connector():
    config = load_config()
    return AnnonceConnector(config.marketplaces["annonce_cz"])


def test_annonce_build_search_url(annonce_connector):
    url = annonce_connector.build_search_url(
        query="RTX 3090",
        min_price=5000,
        max_price=40000,
    )
    assert url.startswith("https://www.annonce.cz/vsechny-inzeraty$18-filter.html?")
    assert "q=RTX+3090" in url
    assert "price_from=5000" in url
    assert "price_to=40000" in url


def test_annonce_parses_sample_fixture(annonce_connector):
    """Fixture: live probe 2026-10-04, 20 cards, 14 priced (D.2: refresh
    > 30 days, → 2026-11-03). Job ads / requests (no price sticker) are
    excluded; dates from .ad-date («29. 9. 2026»)."""
    fixture_path = Path(__file__).parent / "fixtures" / "annonce_sample.html"
    listings = annonce_connector.search_with_html(fixture_path.read_text(encoding="utf-8"))
    assert len(listings) == 14
    first = listings[0]
    assert first.title == "Notebook Sony"
    assert first.price == Decimal("1700")
    assert first.currency == "CZK"
    assert first.external_url == "https://www.annonce.cz/inzerat/notebook-sony-88937515-w2e3ew.html"
    assert first.posted_at == datetime(2026, 9, 29, tzinfo=UTC)
    assert all(l.posted_at is not None for l in listings)
    assert all(l.price > 0 for l in listings)


def test_annonce_publish_auth_check_and_dry_run(annonce_connector, monkeypatch):
    """Publication requires account credentials in live mode and succeeds in dry-run."""
    lot_data = {
        "title": "HP Omen 15",
        "description": "Herní notebook.",
        "category": "electronics",
        "price": 799,
        "item_code": "702",
    }
    dry_res = annonce_connector.publish(lot_data, dry_run=True)
    assert dry_res.external_id.startswith("dry_annonce_")
    assert dry_res.evidence["dry_run"] is True

    from nextlife.connectors.base import ConnectorError
    monkeypatch.setattr(
        "nextlife.services.annonce_browser._credentials",
        lambda: ("invalid@example.com", "wrong-pass"),
    )
    class _DummyResp:
        url = "https://www.annonce.cz/uzivatel/prihlaseni/"
        text = "<html><title>Přihlášení</title><body>Chyba</body></html>"
    class _DummySession:
        def post(self, *a, **kw): return _DummyResp()
        def get(self, *a, **kw): return _DummyResp()
    import curl_cffi.requests as _cr
    monkeypatch.setattr(_cr, "Session", lambda: _DummySession())

    with pytest.raises(ConnectorError, match="авторизация"):
        annonce_connector.publish(lot_data, dry_run=False)


def test_annonce_publish_still_filters_internal_fields(annonce_connector):
    lot_data = {
        "title": "HP Omen",
        "description": "Popis",
        "price_floor": 15000,
    }
    with pytest.raises(InternalFieldLeakageError):
        annonce_connector.publish(lot_data)


def test_annonce_update_and_unpublish_implemented(annonce_connector):
    lot_data = {"title": "Updated title", "description": "Updated desc"}
    res = annonce_connector.update("an-123", lot_data)
    assert res.evidence["dry_run"] is True
    assert annonce_connector.unpublish("an-123", dry_run=True) is True


def test_annonce_price_format_and_live_price_extraction():
    from nextlife.services.annonce_browser import _extract_annonce_live_price, _format_czk_price, _storno_href_for_ad

    assert _format_czk_price("799.00") == "799"
    assert _format_czk_price("799,00 Kč") == "799"
    assert _format_czk_price("1 299.40 CZK") == "1299"
    assert _format_czk_price("0") == ""
    assert _format_czk_price("invalid") == ""

    sample_ad_html = '<strong class="sticker"><span>799 Kč</span></strong>'
    assert _extract_annonce_live_price(sample_ad_html) == 799
    sample_json_html = '"priceSpecification": {"minPrice": 79900.0, "priceCurrency": "CZK"}'
    assert _extract_annonce_live_price(sample_json_html) == 79900

    moje_html = '''
    <div id="ad90145337" class="first">
      <a class="btn btn-red ad-storno-btn" href="/uzivatel/moje-inzeraty/index$15-stornoAd.html?adId=88853445&amp;updateId=U6B7YV">Stornovat</a>
    </div>
    <div class="issue-list info-box"></div>
    '''
    assert _storno_href_for_ad(moje_html, "mobile-pre-m-audio-preamp-90145337-wcrqdc.html") == "/uzivatel/moje-inzeraty/index$15-stornoAd.html?adId=88853445&updateId=U6B7YV"


def test_annonce_forceinit_handled_on_drafts_page(monkeypatch):
    from nextlife.services.annonce_browser import publish_annonce

    calls = []

    class _Resp:
        def __init__(self, url, text):
            self.url = url
            self.text = text

    class _Session:
        def get(self, url, **kw):
            calls.append(url)
            if "continue.html" in url:
                return _Resp(
                    "https://www.annonce.cz/vytvorit-inzerat/obsah-inzeratu/",
                    '<form action="/vytvorit-inzerat/obsah-inzeratu/index$3594-continue.html"><input name="title_inet" value=""></form>',
                )
            if "forceinit" in url:
                return _Resp(
                    "https://www.annonce.cz/vytvorit-inzerat/vyber-kategorie/",
                    '<a href="/vytvorit-inzerat/vyber-kategorie/index$3594-continue.html?categoryId=491" data-name="Zvukové karty" class="final">Zvukové karty</a>',
                )
            if "vyber-kategorie" in url:
                return _Resp(
                    "https://www.annonce.cz/vytvorit-inzerat/",
                    '<html><a href="/vytvorit-inzerat/index$3594-forceinit.html">Vytvořit nový inzerát</a></html>',
                )
            if "99999999-abc.html" in url:
                return _Resp(url, '<strong class="sticker"><span>799 Kč</span></strong>')
            return _Resp(url, "")

        def post(self, url, **kw):
            calls.append(f"POST:{url}")
            return _Resp(
                "https://www.annonce.cz/vytvorit-inzerat/dekujeme.html",
                '<a href="/inzerat/test-99999999-abc.html">Zobrazit</a>',
            )

    monkeypatch.setattr("nextlife.services.annonce_browser._credentials", lambda: ("user@example.com", "secret"))
    monkeypatch.setattr("nextlife.services.annonce_browser._login_session", lambda l, p: (_Session(), [l, p]))
    monkeypatch.setattr("nextlife.services.annonce_browser._photos", lambda code: ([Path("/dev/null")], ""))

    res = publish_annonce({
        "title": "M-Audio MobilePre",
        "description": "Zvukova karta",
        "price": "799.00",
        "category": "Počítače a software / Zvukové karty",
        "item_code": "283",
    })
    assert res.external_url == "https://www.annonce.cz/inzerat/test-99999999-abc.html"
    assert res.evidence["price_czk"] == 799
    assert any("forceinit.html" in c for c in calls)
