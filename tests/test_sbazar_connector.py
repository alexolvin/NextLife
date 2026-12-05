"""Sbazar connector contract tests (M1 A2: repair to live 2026-10-03 markup).

Fixture: tests/fixtures/sbazar_sample.html — captured 2026-10-03 from
https://www.sbazar.cz/hledej/thinkpad (raw HTML: .agent/reports/m1/probes/2026-10-03/sbazar_cz.html).
"""

from decimal import Decimal
from pathlib import Path

import pytest

from nextlife.comms.outgoing_filter import InternalFieldLeakageError
from nextlife.connectors.sbazar import SbazarConnector
from nextlife.core.config import load_config


@pytest.fixture
def sbazar_connector():
    config = load_config()
    return SbazarConnector(config.marketplaces["sbazar_cz"])


def test_sbazar_build_search_url_uses_live_route(sbazar_connector):
    """Route must come from config and match the live /hledej/ route (old /hledat/ is 404)."""
    url = sbazar_connector.build_search_url(query="RTX 3090")
    assert "/hledej/RTX%203090" in url
    assert "/hledat/" not in url
    assert url.startswith("https://www.sbazar.cz")


def test_sbazar_search_404_returns_empty(sbazar_connector, monkeypatch):
    """Sbazar returns 404 for queries with no results; search() must return [] not raise."""
    import httpx

    class _FakeResp:
        status_code = 404
        text = ""

        def raise_for_status(self):
            raise httpx.HTTPStatusError("404", request=httpx.Request("GET", "http://x"), response=self)

    class _FakeClient:
        def get(self, url):
            return _FakeResp()

    monkeypatch.setattr(sbazar_connector, "client", _FakeClient())
    assert sbazar_connector.search("parovna") == []


def test_sbazar_build_search_url_price_params(sbazar_connector):
    url = sbazar_connector.build_search_url(
        query="iPhone 13",
        min_price=8000,
        max_price=12000,
    )
    assert "cena-od=8000" in url
    assert "cena-do=12000" in url


def test_sbazar_publish_dry_run(sbazar_connector):
    """Verify Sbazar publish dry_run returns controlled PublishResult."""
    lot_data = {
        "title": "Apple iPhone 13 128GB Midnight",
        "description": "Telefon ve skvělém stavu, baterie 88 %.",
        "category": "mobily/Apple",
        "price": "12000",
        "item_code": "138",
    }
    res = sbazar_connector.publish(lot_data, dry_run=True)
    assert res is not None
    assert "sbazar" in res.external_id
    assert res.external_url.startswith("https://www.sbazar.cz")
    assert res.evidence.get("dry_run") is True
    assert len(res.evidence.get("steps", [])) > 0


def test_sbazar_publish_still_filters_internal_fields(sbazar_connector):
    """The outgoing-field filter runs on publish."""
    lot_data = {
        "title": "Apple iPhone 13",
        "description": "Telefon",
        "price_floor": 7000,
    }
    with pytest.raises(InternalFieldLeakageError):
        sbazar_connector.publish(lot_data)


def test_sbazar_update_and_unpublish(sbazar_connector):
    """Edit/archive capabilities for Sbazar."""
    lot_data = {"title": "Updated title", "description": "Updated desc"}
    res = sbazar_connector.update("sbazar-138-123", lot_data)
    assert res is not None
    assert sbazar_connector.unpublish("sbazar-138-123") is True


def test_sbazar_parses_real_fixture(sbazar_connector):
    """3 cards in fixture; the Dohodou (non-numeric) price must be skipped."""
    fixture_path = Path(__file__).parent / "fixtures" / "sbazar_sample.html"
    html = fixture_path.read_text(encoding="utf-8")
    listings = sbazar_connector.search_with_html(html)
    assert len(listings) == 2
    assert listings[0].price == Decimal("10999")
    assert listings[0].currency == "CZK"
    assert listings[1].price == Decimal("3700")


def test_sbazar_title_is_listing_title_not_card_text(sbazar_connector):
    fixture_path = Path(__file__).parent / "fixtures" / "sbazar_sample.html"
    html = fixture_path.read_text(encoding="utf-8")
    listings = sbazar_connector.search_with_html(html)
    assert listings[0].title == "Lenovo ThinkPad P14s G.2 TouchLCD SSD 24GB RAM AMD"
    assert listings[1].title == "Notebook Lenovo ThinkPad"


def test_sbazar_external_url_absolute(sbazar_connector):
    fixture_path = Path(__file__).parent / "fixtures" / "sbazar_sample.html"
    html = fixture_path.read_text(encoding="utf-8")
    listings = sbazar_connector.search_with_html(html)
    assert listings[0].external_url == (
        "https://www.sbazar.cz/inzerat/233911845-lenovo-thinkpad-p14s-g2-touchlcd-ssd-24gb-ram-amd"
    )
    assert listings[1].external_url.startswith("https://www.sbazar.cz/inzerat/201095749-")


def test_sbazar_set_location_accepts_content_desc_suggestions(monkeypatch):
    """SBazar locality rows may expose labels in content-desc while text is empty."""
    from nextlife.services import sbazar_form

    xml_form = '<hierarchy><node text="Zadat lokalitu" content-desc="" class="android.widget.TextView" clickable="true" bounds="[40,600][1040,700]" /></hierarchy>'
    xml_search = '<hierarchy><node text="" content-desc="" class="android.widget.EditText" clickable="true" bounds="[40,120][1040,210]" /></hierarchy>'
    xml_results = (
        '<hierarchy>'
        '<node text="" content-desc="Použít aktuální lokaci\nZaměřit moji polohu" class="android.view.View" clickable="true" bounds="[40,260][1040,360]" />'
        '<node text="" content-desc="Praha 4\nPraha, okres Hlavní město Praha, Chodov" class="android.view.View" clickable="true" bounds="[40,380][1040,500]" />'
        '</hierarchy>'
    )
    dumps = iter([xml_form, xml_search, xml_results])
    taps: list[tuple[int, int]] = []

    class _FakeT:
        def _op(self, op, params=None):
            if op == "ui_dump":
                return {"xml": next(dumps, xml_results)}
            if op == "tap":
                taps.append((params["x"], params["y"]))
            return {}

    monkeypatch.setattr(sbazar_form.time, "sleep", lambda _: None)
    steps: list[str] = []
    errors: list[str] = []
    assert sbazar_form._set_location(_FakeT(), "14800", steps, errors) is True
    assert not errors
    assert any("Praha 4" in s for s in steps)
    assert (540, 440) in taps


def test_sbazar_parse_price_czk_handles_decimal_strings():
    from nextlife.services.sbazar_form import _parse_price_czk

    assert _parse_price_czk("799.00") == "799"
    assert _parse_price_czk("799,00") == "799"
    assert _parse_price_czk("1250") == "1250"


def test_sbazar_select_leaf_waits_for_picker_transition(monkeypatch):
    import nextlife.services.sbazar_form as F

    picker_xml = (
        '<hierarchy><node text="Hledat kategorii" />'
        '<node class="android.widget.EditText" bounds="[44,302][1036,434]" text="" />'
        '<node class="android.widget.Button" clickable="true" bounds="[44,511][1036,709]" content-desc="Hudba &gt; Zvuková aparatura" /></hierarchy>'
    )
    still_closing = '<hierarchy><node text="Hledat kategorii" /><node text="Zvuková aparatura" /></hierarchy>'
    form_xml = '<hierarchy><node text="Nahrát média" /><node text="Zvuková aparatura" /><node text="Lokalita" /></hierarchy>'
    reads = iter([picker_xml, picker_xml, still_closing, form_xml])
    monkeypatch.setattr(F, "read_ui", lambda tr: next(reads))
    monkeypatch.setattr(F, "type_into", lambda tr, box, val: None)
    monkeypatch.setattr(F, "tap", lambda tr, box: None)
    monkeypatch.setattr(F.time, "sleep", lambda s: None)

    assert F._select_leaf(object(), "Zvuková aparatura") is True


def test_sbazar_pick_category_taps_bottom_left_of_vybrat_jinou_and_guards_popisek(monkeypatch):
    import nextlife.services.sbazar_form as F

    form_only = (
        '<hierarchy>'
        '<node text="Vyberte kategorii" bounds="[44,950][324,999]" />'
        '<node class="android.view.View" clickable="true" content-desc="Vybrat jinou kategorii" bounds="[44,1021][1036,1659]" />'
        '<node text="Kontaktní informace" bounds="[44,1725][374,1775]" />'
        '</hierarchy>'
    )
    picker_xml = (
        '<hierarchy><node text="Hledat kategorii" />'
        '<node class="android.widget.EditText" bounds="[44,302][1036,434]" text="" /></hierarchy>'
    )
    taps: list[tuple[int, int]] = []

    class _Tr:
        def _op(self, op, body=None):
            if op == "tap":
                taps.append((body["x"], body["y"]))
            return {}

    reads = iter([form_only, picker_xml])
    monkeypatch.setattr(F, "read_ui", lambda tr: next(reads))
    monkeypatch.setattr(F.time, "sleep", lambda s: None)

    steps: list[str] = []
    assert F._open_category_picker(_Tr(), "Zvuková aparatura", steps) == "opened"
    assert taps == [(224, 1624)]

    # Must refuse to overwrite Popisek if picker is not open
    create_form = '<hierarchy><node text="Popisek" /><node class="android.widget.EditText" bounds="[44,464][1036,832]" /></hierarchy>'
    monkeypatch.setattr(F, "read_ui", lambda tr: create_form)
    assert F._select_leaf(_Tr(), "Zvuková aparatura") is False


def test_sbazar_android_publish_passes_rounded_integer_price(monkeypatch, tmp_path):
    import nextlife.services.sbazar_android_publish as SP
    import nextlife.services.sbazar_form as SF

    p = tmp_path / "p1.jpg"
    p.write_bytes(b"jpg")

    class _FakeTr:
        lease_max_duration_s = 60

        def begin(self, *a, **k):
            pass

        def open_app(self):
            pass

        def push_media(self, files):
            pass

        def end(self):
            pass

    seen_price = {}
    monkeypatch.setattr(SP, "make_phone_broker_transport", lambda cfg: _FakeTr())
    monkeypatch.setattr(SP, "_settle", lambda tr, st: None)
    monkeypatch.setattr(SP, "_open_create", lambda tr, st, err: "<hierarchy />")
    monkeypatch.setattr(SP, "_drop_draft", lambda tr, xml, st: None)

    def _fake_form(tr, **kw):
        seen_price["val"] = kw["price"]
        return "https://www.sbazar.cz/inzerat/123456-test"

    monkeypatch.setattr(SF, "complete_sbazar_form", _fake_form)
    res = SP.sbazar_android_publish_listing(
        title="Test", description="Doprava Zásilkovna", price="799.00", photo_paths=[str(p)]
    )
    assert res["ok"] is True
    assert seen_price["val"] == "799"


def test_sbazar_find_named_file_scrolls_existing_list_before_search():
    from nextlife.services import sbazar_ui as SU

    page1 = (
        '<hierarchy>'
        '<node text="Search" content-desc="Search" clickable="true" class="android.widget.Button" bounds="[900,100][1000,180]" />'
        '<node text="proc_1.jpg" class="android.widget.TextView" bounds="[50,300][600,420]" />'
        '<node text="proc_7.jpg" class="android.widget.TextView" bounds="[50,1800][600,1920]" />'
        '</hierarchy>'
    )
    page2 = (
        '<hierarchy>'
        '<node text="proc_7.jpg" class="android.widget.TextView" bounds="[50,300][600,420]" />'
        '<node text="proc_8.jpg" class="android.widget.TextView" bounds="[50,500][600,620]" />'
        '</hierarchy>'
    )
    ops: list[tuple[str, dict]] = []

    class FakeTransport:
        def _op(self, name: str, payload: dict | None = None):
            ops.append((name, payload or {}))
            if name == "ui_dump":
                swipes = sum(1 for op, _ in ops if op == "swipe")
                return {"xml": page1 if swipes == 0 else page2}
            return {}

    xml = SU.find_named_file(FakeTransport(), "proc_8.jpg")
    assert SU.file_row(xml, "proc_8.jpg") is not None
    assert not any(op == "tap" for op, _ in ops)


def test_sbazar_find_named_file_search_supports_autocomplete_and_recovers(monkeypatch):
    from nextlife.services import sbazar_ui as SU

    monkeypatch.setattr(SU.time, "sleep", lambda _s: None)
    initial = (
        '<hierarchy>'
        '<node text="" content-desc="Search" clickable="true" class="android.widget.Button" bounds="[900,100][1000,180]" />'
        '</hierarchy>'
    )
    search_overlay = (
        '<hierarchy>'
        '<node text="" class="android.widget.AutoCompleteTextView" bounds="[120,100][960,180]" />'
        '</hierarchy>'
    )
    search_result = (
        '<hierarchy>'
        '<node text="proc_8.jpg" class="android.widget.TextView" bounds="[50,400][600,520]" />'
        '</hierarchy>'
    )
    ops: list[tuple[str, dict]] = []
    state = {"search_open": False, "typed": False}

    class FakeTransport:
        def _op(self, name: str, payload: dict | None = None):
            ops.append((name, payload or {}))
            if name == "tap" and payload == {"x": 950, "y": 140}:
                state["search_open"] = True
            if name == "text":
                state["typed"] = True
            if name == "ui_dump":
                if state["typed"]:
                    return {"xml": search_result}
                return {"xml": search_overlay if state["search_open"] else initial}
            return {}

    xml = SU.find_named_file(FakeTransport(), "proc_8.jpg")
    assert SU.file_row(xml, "proc_8.jpg") is not None
    assert any(op == "text" and payload.get("text") == "proc_8.jpg" for op, payload in ops)


def test_sbazar_select_leaf_retries_first_word_when_full_query_empty(monkeypatch):
    from nextlife.services import sbazar_form as SF

    monkeypatch.setattr(SF.time, "sleep", lambda _s: None)
    picker_xml = (
        '<hierarchy>'
        '<node text="" content-desc="Všechny kategorie" class="android.view.View" bounds="[154,147][599,215]" />'
        '<node text="" class="android.widget.EditText" bounds="[47,283][1033,387]" />'
        '</hierarchy>'
    )
    empty_xml = (
        '<hierarchy>'
        '<node text="" content-desc="Všechny kategorie" class="android.view.View" bounds="[154,147][599,215]" />'
        '<node text="Zvuková aparatura" class="android.widget.EditText" bounds="[47,283][1033,387]" />'
        '<node text="Nepodařilo se nám najít žádné nabídky" class="android.view.View" bounds="[50,500][900,600]" />'
        '</hierarchy>'
    )
    hit_xml = (
        '<hierarchy>'
        '<node text="" content-desc="Všechny kategorie" class="android.view.View" bounds="[154,147][599,215]" />'
        '<node text="Zvuková" class="android.widget.EditText" bounds="[47,283][1033,387]" />'
        '<node text="" content-desc="Zvuková aparatura , Hudba, knihy" clickable="true" class="android.widget.Button" bounds="[0,456][1080,643]" />'
        '</hierarchy>'
    )
    done_xml = (
        '<hierarchy>'
        '<node text="Co prodáváte" class="android.view.View" bounds="[44,300][500,360]" />'
        '<node text="" content-desc="Zvuková aparatura" class="android.view.View" bounds="[44,1700][900,1800]" />'
        '</hierarchy>'
    )
    state = {"query": "", "picked": False}

    class FakeTransport:
        def _op(self, name: str, payload: dict | None = None):
            if name == "text":
                state["query"] = (payload or {}).get("text", "")
            elif name == "tap" and (payload or {}).get("y", 0) > 450:
                state["picked"] = True
            elif name == "ui_dump":
                if state["picked"]:
                    return {"xml": done_xml}
                if state["query"] == "Zvuková aparatura":
                    return {"xml": empty_xml}
                if state["query"] == "Zvuková":
                    return {"xml": hit_xml}
                return {"xml": picker_xml}
            return {}

    assert SF._select_leaf(FakeTransport(), "Zvuková aparatura") is True
    assert state["picked"] is True


def test_sbazar_settle_and_open_create_relaunches_if_not_on_home(monkeypatch):
    from nextlife.services import sbazar_android_publish as SP

    monkeypatch.setattr(SP.time, "sleep", lambda _s: None)
    launcher = '<hierarchy><node text="File Manager" clickable="true" bounds="[10,10][200,200]" /></hierarchy>'
    form = '<hierarchy><node text="Vytvořit nabídku" clickable="true" bounds="[10,10][300,100]" /><node text="Zavřít" clickable="true" bounds="[900,10][1050,100]" /></hierarchy>'
    home = '<hierarchy><node text="Přidat" clickable="true" bounds="[400,2100][680,2350]" /></hierarchy>'
    create = '<hierarchy><node text="Co prodáváte" bounds="[40,300][500,360]" /></hierarchy>'
    state = {"step": 0}
    ops: list[str] = []

    class FakeTransport:
        def _op(self, name: str, payload: dict | None = None):
            ops.append(name)
            if name == "ui_dump":
                idx = state["step"]
                return {"xml": [form, launcher, home, create][min(idx, 3)]}
            if name in ("tap", "launch"):
                state["step"] += 1
            return {}

    steps: list[str] = []
    errors: list[str] = []
    SP._settle(FakeTransport(), steps)
    assert "closed leftover form" in steps
    xml = SP._open_create(FakeTransport(), steps, errors)
    assert xml is not None and "create offer screen open" in steps
    assert "launch" in ops


def test_sbazar_complete_form_stops_on_unverified_phone_sms_gate(monkeypatch):
    from nextlife.services import sbazar_form as SF

    monkeypatch.setattr(SF.time, "sleep", lambda _s: None)
    monkeypatch.setattr(SF, "_attach_photos", lambda *a, **k: True)
    monkeypatch.setattr(SF, "_set_location", lambda *a, **k: True)
    monkeypatch.setattr(SF, "_pick_category", lambda *a, **k: True)
    monkeypatch.setattr(SF, "_seller", lambda _p: ("14800", "773177729"))
    monkeypatch.setattr(SF, "leave_draft", lambda _t: None)

    top_form = (
        '<hierarchy>'
        '<node text="Co prodáváte" bounds="[40,300][500,360]" />'
        '<node text="" class="android.widget.EditText" bounds="[40,380][1000,480]" />'
        '<node text="Popisek" bounds="[40,700][500,760]" />'
        '<node text="" class="android.widget.EditText" bounds="[40,780][1000,980]" />'
        '<node text="Kč" bounds="[900,1150][1000,1220]" />'
        '<node text="" class="android.widget.EditText" bounds="[40,1140][880,1240]" />'
        '</hierarchy>'
    )
    bottom_unverified = (
        '<hierarchy>'
        '<node text="+420" bounds="[40,1200][220,1300]" />'
        '<node text="773 177 729" class="android.widget.EditText" bounds="[240,1200][1000,1300]" />'
        '<node text="Telefon není ověřený" bounds="[240,1320][700,1370]" />'
        '<node text="Zobrazit telefon u nabídky" class="android.widget.CheckBox" checked="true" clickable="true" bounds="[40,1400][800,1480]" />'
        '<node text="Souhlasím" class="android.widget.CheckBox" checked="true" clickable="true" bounds="[40,1500][800,1580]" />'
        '<node text="Odeslat ověřovací SMS" clickable="true" class="android.widget.Button" bounds="[40,1600][1000,1720]" />'
        '</hierarchy>'
    )
    state = {"phase": 0, "desc_done": False, "price_done": False}

    class FakeTransport:
        def _op(self, name: str, payload: dict | None = None):
            if name == "text":
                txt = (payload or {}).get("text", "")
                if "Zásilkovna" in txt:
                    state["desc_done"] = True
                elif txt == "799":
                    state["price_done"] = True
            elif name == "swipe" and state["price_done"]:
                state["phase"] = 1
            if name == "ui_dump":
                if state["phase"] == 0:
                    if state["desc_done"]:
                        return {"xml": '<hierarchy><node text="Zásilkovna" bounds="[40,780][1000,980]" /><node text="Kč" bounds="[900,1150][1000,1220]" /><node text="799" class="android.widget.EditText" bounds="[40,1140][880,1240]" /></hierarchy>'}
                    return {"xml": top_form}
                return {"xml": bottom_unverified}
            return {}

    steps: list[str] = []
    errors: list[str] = []
    url = SF.complete_sbazar_form(
        FakeTransport(),
        title="M-AUDIO MobilePre USB",
        description="Test Zásilkovna",
        price="799.00",
        category="Zvuková aparatura",
        photo_names=["a.jpg"],
        steps=steps,
        errors=errors,
    )
    assert url == ""
    assert any("Telefon není ověřený" in e and "Odeslat ověřovací SMS" in e for e in errors), errors
    assert not any("Zveřejnit" in s for s in steps)


def test_sbazar_attach_photos_closes_lagging_documents_drawer(monkeypatch):
    from nextlife.services import sbazar_form as SF

    monkeypatch.setattr(SF.time, "sleep", lambda _s: None)
    form_xml = '<hierarchy><node text="Nahrát média" clickable="true" bounds="[40,300][400,400]" /></hierarchy>'
    drawer_xml = '<hierarchy><node text="Bug reports" clickable="true" bounds="[40,300][400,400]" /></hierarchy>'
    cam_xml = '<hierarchy><node text="Z galerie" clickable="true" bounds="[40,1800][400,1900]" /><node text="Hotovo" clickable="true" bounds="[800,1800][1040,1900]" /></hierarchy>'
    gallery_xml = '<hierarchy><node text="a.jpg" clickable="true" bounds="[40,400][600,520]" /></hierarchy>'

    done_xml = '<hierarchy><node text="Titulní" clickable="false" bounds="[40,300][400,400]" /></hierarchy>'

    state = {"phase": "form"}

    class FakeTransport:
        def _op(self, name: str, payload: dict | None = None):
            if name == "tap":
                if state["phase"] == "form":
                    state["phase"] = "drawer"
                elif state["phase"] == "cam":
                    state["phase"] = "gallery" if payload and payload.get("x", 0) < 500 else "done"
                elif state["phase"] == "gallery":
                    state["phase"] = "cam"
            elif name == "keyevent" and state["phase"] == "drawer":
                state["phase"] = "cam"
            elif name == "ui_dump":
                return {
                    "xml": {
                        "form": form_xml,
                        "drawer": drawer_xml,
                        "cam": cam_xml,
                        "gallery": gallery_xml,
                        "done": done_xml,
                    }[state["phase"]]
                }
            return {}

    steps: list[str] = []
    errors: list[str] = []
    assert SF._attach_photos(FakeTransport(), ["a.jpg"], steps, errors) is True
    assert "photo 1: a.jpg" in steps
