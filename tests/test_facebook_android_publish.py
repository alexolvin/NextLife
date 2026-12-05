"""Unit tests for Facebook Marketplace PhoneBroker publish flow."""

from __future__ import annotations

from nextlife.services import facebook_android_publish as FB


def test_fb_dry_run_validates_fields_and_skips_broker(monkeypatch):
    monkeypatch.setattr(FB, "_photo_files", lambda paths, code: ["a.jpg", "b.jpg"])
    res = FB.facebook_android_publish_listing(
        title="M-AUDIO MobilePre USB zvuková karta",
        description="Popis s dopravou Zásilkovna",
        price="799.00",
        category="Elektronika a počítače / Televize a audio",
        condition_key="used",
        dry_run=True,
        item_code="283",
    )
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert "price:799" in res["steps"]
    assert "photos:2" in res["steps"]


def test_fb_category_and_condition_mapping():
    assert "Musical Instruments" in FB._category_candidates("Hudba a audio")
    assert "Electronics & Computers" in FB._category_candidates("Elektronika a počítače / Televize a audio")
    assert FB._condition_candidates("new") == ("New",)
    assert "Used - Good" in FB._condition_candidates("used")
    assert "Used - Like New" in FB._condition_candidates("like_new")


def test_fb_attach_photos_selects_album_and_checks_count(monkeypatch):
    monkeypatch.setattr(FB.time, "sleep", lambda _s: None)
    monkeypatch.setattr(FB, "_save_evidence", lambda *_a, **_k: "")

    form_xml = '<hierarchy><node text="New listing" bounds="[0,0][1080,200]" /><node text="" content-desc="Add photos, Required" clickable="true" class="android.widget.Button" bounds="[33,472][1047,649]" /></hierarchy>'
    picker_gallery = (
        '<hierarchy>'
        '<node text="" content-desc="Change album, Gallery" clickable="true" class="android.widget.Button" bounds="[143,244][379,310]" />'
        '<node text="" content-desc="Take Photo" clickable="true" class="android.widget.Button" bounds="[0,346][364,709]" />'
        '<node text="" content-desc="Photo 1" clickable="true" checked="false" class="android.widget.CheckBox" bounds="[364,346][727,709]" />'
        '<node text="" content-desc="Photo 2" clickable="true" checked="false" class="android.widget.CheckBox" bounds="[727,346][1080,709]" />'
        '</hierarchy>'
    )
    albums_xml = (
        '<hierarchy>'
        '<node text="" content-desc="Gallery, ," clickable="true" class="android.widget.RadioButton" bounds="[0,283][1080,404]" />'
        '<node text="" content-desc="sess123, ," clickable="true" class="android.widget.RadioButton" bounds="[0,407][1080,528]" />'
        '</hierarchy>'
    )
    picker_album_done = (
        '<hierarchy>'
        '<node text="" content-desc="Take Photo" clickable="true" class="android.widget.Button" bounds="[0,346][364,709]" />'
        '<node text="" content-desc="Photo 1" clickable="true" checked="false" class="android.widget.CheckBox" bounds="[364,346][727,709]" />'
        '<node text="" content-desc="Photo 2" clickable="true" checked="false" class="android.widget.CheckBox" bounds="[727,346][1080,709]" />'
        '<node text="Next" content-desc="Next" clickable="true" class="android.widget.Button" bounds="[860,120][1050,220]" />'
        '</hierarchy>'
    )
    after_form = '<hierarchy><node text="New listing" bounds="[0,0][1080,200]" /><node text="Photos: 2/10" bounds="[33,720][729,738]" /></hierarchy>'

    state = {"screen": "form", "picked": 0}
    taps: list[tuple[int, int]] = []

    class FakeTransport:
        def _op(self, name: str, payload: dict | None = None):
            if name == "tap":
                pt = (payload["x"], payload["y"])
                taps.append(pt)
                if state["screen"] == "form":
                    state["screen"] = "picker_gallery"
                elif state["screen"] == "picker_gallery" and pt[1] < 320:
                    state["screen"] = "albums"
                elif state["screen"] == "albums" and pt[1] > 400:
                    state["screen"] = "picker_album"
                elif state["screen"] == "picker_album" and pt[1] > 320:
                    state["picked"] += 1
                elif state["screen"] == "picker_album" and pt[1] < 240:
                    state["screen"] = "after_form"
            elif name == "ui_dump":
                return {
                    "xml": {
                        "form": form_xml,
                        "picker_gallery": picker_gallery,
                        "albums": albums_xml,
                        "picker_album": picker_album_done,
                        "after_form": after_form,
                    }[state["screen"]]
                }
            return {}

    steps: list[str] = []
    errors: list[str] = []
    assert FB._attach_photos(FakeTransport(), 2, "sess123", steps, errors) is True
    assert state["picked"] == 2
    assert "album sess123" in steps
    assert "photos attached: 2" in steps


def test_fb_submit_and_verify_extracts_live_url_from_share(monkeypatch):
    monkeypatch.setattr(FB.time, "sleep", lambda _s: None)
    monkeypatch.setattr(FB, "_save_evidence", lambda *_a, **_k: "")

    form_xml = '<hierarchy><node text="Publish" content-desc="Publish" clickable="true" class="android.widget.Button" bounds="[876,104][1080,225]" /></hierarchy>'
    selling_xml = '<hierarchy><node text="Selling" bounds="[132,104][849,225]" /><node text="" content-desc="Your listings" clickable="true" class="android.widget.Button" bounds="[215,247][493,346]" /></hierarchy>'
    your_listings_xml = '<hierarchy><node text="" content-desc="M-AUDIO MobilePre USB · 799 Kč" clickable="true" class="android.widget.Button" bounds="[30,500][1050,700]" /></hierarchy>'
    detail_xml = '<hierarchy><node text="M-AUDIO MobilePre USB" bounds="[30,500][900,600]" /><node text="" content-desc="Share" clickable="true" class="android.widget.Button" bounds="[800,120][950,220]" /></hierarchy>'
    share_xml = '<hierarchy><node text="https://www.facebook.com/marketplace/item/123456789012345/" bounds="[40,1200][1000,1300]" /></hierarchy>'

    state = {"phase": "form"}

    class FakeTransport:
        def _op(self, name: str, payload: dict | None = None):
            if name == "tap":
                if state["phase"] == "form":
                    state["phase"] = "selling"
                elif state["phase"] == "selling":
                    state["phase"] = "your_listings"
                elif state["phase"] == "your_listings":
                    state["phase"] = "detail"
                elif state["phase"] == "detail":
                    state["phase"] = "share"
            elif name == "ui_dump":
                return {
                    "xml": {
                        "form": form_xml,
                        "selling": selling_xml,
                        "your_listings": your_listings_xml,
                        "detail": detail_xml,
                        "share": share_xml,
                    }[state["phase"]]
                }
            return {}

    steps: list[str] = []
    errors: list[str] = []
    url, ext_id = FB._submit_and_verify(FakeTransport(), "M-AUDIO MobilePre USB", steps, errors)
    assert url == "https://www.facebook.com/marketplace/item/123456789012345/"
    assert ext_id == "123456789012345"
    assert not errors


def test_fb_copy_listing_url_via_clipboard_uses_more_share_copy_and_paste(monkeypatch):
    monkeypatch.setattr(FB.time, "sleep", lambda _s: None)
    monkeypatch.setattr(FB, "_save_evidence", lambda *_a, **_k: "")

    detail = '<hierarchy><node text="" content-desc="More" clickable="true" class="android.widget.Button" bounds="[788,1287][1036,1481]" /></hierarchy>'
    more_menu = '<hierarchy><node text="Share listing" content-desc="Share listing" clickable="true" bounds="[0,2116][1080,2270]" /></hierarchy>'
    share_sheet = '<hierarchy><node text="Copy link" content-desc="Copy link" clickable="true" class="android.widget.Button" bounds="[0,1962][1080,2116]" /></hierarchy>'
    yl_search = '<hierarchy><node text="Search your listings" class="android.widget.EditText" bounds="[132,426][1025,476]" /></hierarchy>'
    yl_pasted = '<hierarchy><node text="https://www.facebook.com/marketplace/item/1156201707139377/" class="android.widget.EditText" bounds="[132,426][1025,476]" /></hierarchy>'

    state = {"step": "detail", "pasted": False}

    class FakeTransport:
        def _op(self, name: str, payload: dict | None = None):
            if name == "tap":
                if state["step"] == "detail":
                    state["step"] = "more"
                elif state["step"] == "more":
                    state["step"] = "share"
                elif state["step"] == "share":
                    state["step"] = "copied"
            elif name == "keyevent":
                if payload and payload.get("keycode") == 4:
                    state["step"] = "yl"
                elif payload and payload.get("keycode") == 279:
                    state["pasted"] = True
            elif name == "clear_text":
                state["pasted"] = False
            elif name == "ui_dump":
                if state["step"] == "yl":
                    return {"xml": yl_pasted if state["pasted"] else yl_search}
                return {"xml": {"detail": detail, "more": more_menu, "share": share_sheet, "copied": share_sheet}[state["step"]]}
            return {}

    steps: list[str] = []
    url, ext_id = FB._copy_listing_url_via_clipboard(FakeTransport(), steps)
    assert url == "https://www.facebook.com/marketplace/item/1156201707139377/"
    assert ext_id == "1156201707139377"
    assert "copied FB URL via clipboard" in steps
