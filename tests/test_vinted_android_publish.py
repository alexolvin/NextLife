"""Unit tests for Vinted Android PhoneBroker publish flow."""

from __future__ import annotations

from nextlife.services import vinted_android_publish as VP


def test_vinted_android_dry_run(monkeypatch):
    monkeypatch.setattr(VP, "_photo_files", lambda paths, code: ["a.jpg", "b.jpg"])
    res = VP.vinted_android_publish_listing(
        title="M-AUDIO MobilePre USB zvuková karta",
        description="Plně funkční USB audio rozhraní.",
        price="799.00",
        category="Elektronika / Sluchátka a přenosné audio",
        dry_run=True,
        item_code="283",
    )
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert "price:799" in res["steps"]
    assert "photos:2" in res["steps"]


def test_vinted_category_path_and_brand_extraction():
    assert VP._category_path_steps("Elektronika / Sluchátka a přenosné audio") == (
        "Elektronika",
        "Audio, sluchátka a hi-fi",
        "Příslušenství k audiozařízením",
        "Další audio příslušenství",
    )
    assert VP._category_path_steps("Počítačové příslušenství") == (
        "Elektronika",
        "Počítače a příslušenství",
        "Počítačové příslušenství",
    )
    assert VP._extract_brand("M-AUDIO MobilePre USB zvuková karta") == "M-Audio"


def test_vinted_attach_photos_picks_tiles_in_order_and_confirms(monkeypatch):
    monkeypatch.setattr(VP.time, "sleep", lambda _s: None)
    monkeypatch.setattr(VP, "_save_evidence", lambda *_a, **_k: "")

    form_xml = '<hierarchy><node text="Nabídnout předmět" bounds="[166,154][1036,209]" /><node text="Přidat fotky" bounds="[477,650][691,705]" /></hierarchy>'
    picker_tpl = (
        '<hierarchy>'
        '<node text="HOTOVO" bounds="[910,159][1055,204]" />'
        '<node text="vybráno {sel} z 20" bounds="[44,294][1036,349]" />'
        '<node text="" clickable="true" bounds="[44,654][360,970]" />'
        '<node text="Fotoaparát" bounds="[130,842][274,882]" />'
        '<node text="" clickable="true" bounds="[382,654][698,970]" />'
        '<node text="" content-desc="Obrázek" bounds="[382,654][698,970]" />'
        '<node text="" clickable="true" bounds="[720,654][1036,970]" />'
        '<node text="" content-desc="Obrázek" bounds="[720,654][1036,970]" />'
        '</hierarchy>'
    )
    state = {"screen": "form", "sel": 0}
    taps: list[tuple[int, int]] = []

    class FakeTransport:
        def _op(self, name: str, payload: dict | None = None):
            if name == "tap":
                pt = (payload["x"], payload["y"])
                taps.append(pt)
                if state["screen"] == "form":
                    state["screen"] = "picker"
                elif state["screen"] == "picker" and pt[1] > 600:
                    state["sel"] += 1
                elif state["screen"] == "picker" and pt[1] < 240:
                    state["screen"] = "form"
            elif name == "ui_dump":
                if state["screen"] == "form":
                    return {"xml": form_xml}
                return {"xml": picker_tpl.format(sel=state["sel"])}
            return {}

    steps: list[str] = []
    errors: list[str] = []
    assert VP._attach_photos(FakeTransport(), ["a.jpg", "b.jpg"], steps, errors) is True
    assert state["sel"] == 2
    # Must tap tile 1 before tile 2 (cover first), never Camera cell [44..360]
    tile_taps = [pt for pt in taps if pt[1] > 600 and pt[1] != 677]
    assert tile_taps[0][0] < tile_taps[1][0]
    assert "photos attached: 2" in steps


def test_vinted_submit_and_verify_reads_live_url_from_share(monkeypatch):
    from nextlife.connectors import vinted as VC_MOD

    monkeypatch.setattr(VP.time, "sleep", lambda _s: None)
    monkeypatch.setattr(VP, "_save_evidence", lambda *_a, **_k: "")
    monkeypatch.setattr(
        VC_MOD,
        "VintedConnector",
        type("EmptyCatalog", (), {"__init__": lambda self, _c: None, "search": lambda self, *a, **k: []}),
    )

    form_xml = '<hierarchy><node text="Nabídnout předmět" bounds="[166,154][1036,209]" /><node text="Vystavit" bounds="[465,2138][615,2193]" /></hierarchy>'
    profil_xml = '<hierarchy><node text="M-AUDIO MobilePre USB zvuková karta" bounds="[40,600][900,720]" /></hierarchy>'
    detail_xml = '<hierarchy><node text="M-AUDIO MobilePre USB" bounds="[40,300][900,400]" /><node text="Sdílet" clickable="true" bounds="[800,120][960,220]" /></hierarchy>'
    share_xml = '<hierarchy><node text="https://www.vinted.cz/items/987654321-m-audio-mobilepre-usb" bounds="[40,1200][1000,1300]" /></hierarchy>'

    state = {"phase": "form"}

    class FakeTransport:
        def _op(self, name: str, payload: dict | None = None):
            if name == "tap":
                if state["phase"] == "form":
                    state["phase"] = "profil"
                elif state["phase"] == "profil":
                    state["phase"] = "detail"
                elif state["phase"] == "detail":
                    state["phase"] = "share"
            elif name == "ui_dump":
                return {
                    "xml": {
                        "form": form_xml,
                        "profil": profil_xml,
                        "detail": detail_xml,
                        "share": share_xml,
                    }[state["phase"]]
                }
            return {}

    steps: list[str] = []
    errors: list[str] = []
    url, ext_id = VP._submit_and_verify(FakeTransport(), "M-AUDIO MobilePre USB zvuková karta", steps, errors)
    assert url == "https://www.vinted.cz/items/987654321-m-audio-mobilepre-usb"
    assert ext_id == "987654321"
    assert not errors


def test_vinted_tap_text_row_scrolls_up_when_field_is_above_viewport(monkeypatch):
    monkeypatch.setattr(VP.time, "sleep", lambda _s: None)
    bottom_xml = '<hierarchy><node text="Cena" bounds="[88,1400][185,1460]" /></hierarchy>'
    upper_xml = '<hierarchy><node text="Stav" bounds="[88,773][170,828]" /></hierarchy>'
    state = {"offset": 1}
    taps: list[tuple[int, int]] = []

    class FakeTransport:
        def _op(self, name: str, payload: dict | None = None):
            if name == "swipe":
                # y1 < y2 means scroll up (pull content down)
                state["offset"] += -1 if payload["y1"] < payload["y2"] else 1
                state["offset"] = max(0, min(state["offset"], 1))
            elif name == "tap":
                taps.append((payload["x"], payload["y"]))
            elif name == "ui_dump":
                return {"xml": upper_xml if state["offset"] == 0 else bottom_xml}
            return {}

    assert VP._tap_text_row(FakeTransport(), "Stav", bottom_bias=False, down_scrolls=2, up_scrolls=2) is True
    assert taps == [(540, 800)]


def test_vinted_soften_title_avoids_excess_uppercase():
    res = VP._soften_vinted_title("M-AUDIO MobilePre USB zvuková karta", 80)
    assert res == "M-Audio MobilePre usb zvuková karta"
    assert sum(1 for ch in res if ch.isupper()) <= 5


def test_vinted_select_album_picks_session_folder_when_present(monkeypatch):
    monkeypatch.setattr(VP.time, "sleep", lambda _s: None)
    picker_xml = (
        '<hierarchy>'
        '<node text="Nedávné fotky" content-desc="Fotoalba" bounds="[369,156][639,211]" />'
        '</hierarchy>'
    )
    albums_xml = (
        '<hierarchy>'
        '<node text="Nedávné fotky" bounds="[40,300][500,380]" />'
        '<node text="sess-vinted-42" bounds="[40,420][600,500]" />'
        '</hierarchy>'
    )
    state = {"menu": False}
    taps: list[tuple[int, int]] = []

    class FakeTransport:
        def _op(self, name: str, payload: dict | None = None):
            if name == "tap":
                taps.append((payload["x"], payload["y"]))
                state["menu"] = not state["menu"]
            elif name == "ui_dump":
                return {"xml": albums_xml if state["menu"] else picker_xml}
            return {}

    steps: list[str] = []
    VP._select_album(FakeTransport(), "sess-vinted-42", steps)
    assert "album sess-vinted-" in steps
    assert len(taps) == 2


def test_vinted_submit_and_verify_handles_predmet_vystaven_and_catalog(monkeypatch):
    from types import SimpleNamespace
    from nextlife.connectors import vinted as VC_MOD

    monkeypatch.setattr(VP.time, "sleep", lambda _s: None)
    monkeypatch.setattr(VP, "_save_evidence", lambda *_a, **_k: "")

    form_xml = '<hierarchy><node text="Nabídnout předmět" bounds="[166,154][1036,209]" /><node text="Vystavit" bounds="[465,2138][615,2193]" /></hierarchy>'
    created_xml = '<hierarchy><node text="Předmět vystaven" bounds="[44,1200][500,1260]" /><node text="Vystavit další" bounds="[44,1800][900,1900]" /><node text="Později" bounds="[400,2000][680,2100]" /></hierarchy>'
    home_xml = '<hierarchy><node text="Domů" bounds="[40,2200][200,2260]" /></hierarchy>'

    class FakeVintedConnector:
        def __init__(self, _cfg):
            pass
        def search(self, query: str, limit: int = 10):
            return [
                SimpleNamespace(
                    title="M-Audio MobilePre usb zvuková karta",
                    external_url="https://www.vinted.cz/items/11089744584-m-audio-mobilepre-usb-zvukova-karta",
                )
            ]

    monkeypatch.setattr(VC_MOD, "VintedConnector", FakeVintedConnector)
    state = {"step": 0}

    class FakeTransport:
        def _op(self, name: str, payload: dict | None = None):
            if name == "tap":
                state["step"] += 1
            elif name == "ui_dump":
                return {"xml": [form_xml, created_xml, home_xml][min(state["step"], 2)]}
            return {}

    steps: list[str] = []
    errors: list[str] = []
    url, ext_id = VP._submit_and_verify(FakeTransport(), "M-Audio MobilePre usb zvuková karta", steps, errors)
    assert url == "https://www.vinted.cz/items/11089744584-m-audio-mobilepre-usb-zvukova-karta"
    assert ext_id == "11089744584"
    assert "listing created banner closed" in steps
    assert "verified in live catalog" in steps
    assert not errors


def test_vinted_push_ordered_photos_strips_exif_and_pushes_cover_last(tmp_path, monkeypatch):
    from PIL import Image

    img1 = tmp_path / "cover.jpg"
    img2 = tmp_path / "mid.jpg"
    img3 = tmp_path / "last.jpg"
    for p in (img1, img2, img3):
        Image.new("RGB", (16, 16), color=(100, 120, 140)).save(p, format="JPEG")

    sleeps: list[float] = []
    pushed: list[str] = []
    monkeypatch.setattr(VP.time, "sleep", lambda s: sleeps.append(s))

    class FakeTransport:
        def push_media(self, paths):
            assert len(paths) == 1
            pushed.append(paths[0].name)
            return {"directory": "/sdcard/Pictures/phonebroker/lease-99"}

    album = VP._push_ordered_photos(FakeTransport(), [img1, img2, img3])
    assert album == "lease-99"
    assert pushed == ["last.jpg", "mid.jpg", "cover.jpg"]
    assert sleeps[-1] == VP._COVER_PUSH_DELAY_S
    assert sleeps[0] == VP._STEP_PUSH_DELAY_S
