"""Bazoš Android publish: screen decisions only. The phone is not leased."""

from pathlib import Path


def _node(text: str = "", desc: str = "", bounds: str = "", cls: str = "android.widget.TextView", rid: str = "") -> str:
    return (
        f'<node text="{text}" content-desc="{desc}" resource-id="{rid}" '
        f'class="{cls}" bounds="{bounds}" />'
    )


def test_section_labels_cover_every_tree_key():
    from nextlife.core.config import load_config
    from nextlife.services.bazos_android_publish import section_label

    tops = [node["top"] for node in load_config().marketplaces["bazos_cz"].category_tree]
    assert len(tops) == 20
    labels = [section_label(top) for top in tops]
    assert all(labels)
    assert section_label("pc") == "PC"
    assert section_label("mobil") == "Mobily"
    assert section_label("sluzby") == "Služby"
    assert section_label("ostatni") == "Ostatní"
    assert section_label("not-a-section") is None


def test_rubric_is_exact_and_rejects_a_model_name():
    from nextlife.services.bazos_android_publish import rubric_label

    assert rubric_label("pc", "Notebooky") == "Notebooky"
    assert rubric_label("pc", "notebooky") == "Notebooky"
    assert rubric_label("foto", "Objektivy") == "Objektivy"
    assert rubric_label("mobil", "Apple") == "Apple"
    assert rubric_label("mobil", "iphone") is None
    assert rubric_label("pc", "Ostatní") == "Ostatní"


def test_screen_kind_and_field_roles_from_the_mapped_form():
    from nextlife.services.bazos_android_publish import field_roles, screen_kind

    form = "<hierarchy>" + "".join(
        [
            _node("Add photos", bounds="[496,411][695,458]"),
            _node("Start voice recording", bounds="[926,859][1058,991]"),
            _node("Location (ZIP)", bounds="[973,1121][1036,1168]"),
            _node("Select section", bounds="[973,1331][1036,1378]"),
            _node("Select category", bounds="[973,1541][1036,1588]"),
            _node("Choose another option", bounds="[731,1797][1036,1929]"),
            _node("Ad submitting", bounds="[44,163][350,221]"),
            _node("", bounds="[44,640][1036,772]", cls="android.widget.EditText"),
            _node("", bounds="[44,860][948,992]", cls="android.widget.EditText"),
            _node("", bounds="[44,1709][1036,1841]", cls="android.widget.EditText"),
        ]
    ) + "</hierarchy>"
    assert screen_kind(form) == "form"
    roles = field_roles(form)
    assert set(roles) == {"title", "description", "price"}
    assert roles["title"]["bounds"][1] == 640
    assert roles["description"]["bounds"][1] == 860
    assert roles["price"]["bounds"][1] == 1709

    assert screen_kind("<hierarchy>" + _node("All sections") + _node("Sections") + "</hierarchy>") == "sections"
    assert screen_kind("<hierarchy>" + _node("CONTINUE") + "</hierarchy>") == "scam"
    assert screen_kind("<hierarchy></hierarchy>") == "unknown"


def test_new_photo_descs_ignore_photos_already_on_the_phone():
    from nextlife.services.bazos_android_publish import new_photo_descs

    old = "Photo taken on Sep 29, 2026 17:18"
    fresh = "Photo taken on Oct 29, 2026 23:55"
    assert new_photo_descs([old, old], [old, old, fresh]) == [fresh]
    assert new_photo_descs([old], [old]) == []


def test_fresh_photo_boxes_skip_the_unchanged_probe_grid():
    """The probe picker showed the same three rows before and after push_media."""
    from nextlife.services.bazos_android_publish import fresh_photo_boxes

    old = "Photo taken on Sep 29, 2026 17:18"
    grid = [
        (old, (0, 1309, 358, 1667)),
        (old, (361, 1309, 719, 1667)),
        (old, (722, 1309, 1080, 1667)),
    ]
    assert fresh_photo_boxes(grid, grid) == []
    shifted = [
        (old, (0, 400, 358, 758)),
        (old, (361, 400, 719, 758)),
        (old, (722, 400, 1080, 758)),
        (old, (0, 800, 358, 1158)),
        (old, (361, 800, 719, 1158)),
    ]
    assert fresh_photo_boxes(grid, shifted) == []


def test_fresh_photo_boxes_use_bounds_when_the_caption_repeats():
    from nextlife.services.bazos_android_publish import fresh_photo_boxes

    old = "Photo taken on Sep 29, 2026 17:18"
    new = "Photo taken on Oct 31, 2026 12:00"
    before = [
        (old, (0, 1309, 358, 1667)),
        (old, (361, 1309, 719, 1667)),
        (old, (722, 1309, 1080, 1667)),
    ]
    added = (old, (0, 1700, 358, 2058))
    assert fresh_photo_boxes(before, [*before, added]) == [added[1]]
    newcomers = [
        (new, (0, 1700, 358, 2058)),
        (new, (361, 1700, 719, 2058)),
    ]
    assert fresh_photo_boxes(before, [*before, *newcomers]) == [box for _desc, box in newcomers]


def test_cover_is_made_newest_so_it_is_the_main_photo(monkeypatch, tmp_path):
    """The ad's main photo is the first row the system gallery lists, and the
    gallery is ordered by media recency. So the cover must be the strictly
    newest media: it is pushed in a separate call AFTER the rest, with its
    mtime bumped to now just before that push (and restored afterwards)."""
    import os
    import nextlife.services.bazos_android_publish as M

    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"cover")
    rest_files = [tmp_path / f"p{i}.jpg" for i in range(3)]
    for f in rest_files:
        f.write_bytes(b"x")
    files = [cover] + rest_files  # cover-first, as _item_publish_photos returns

    events: list[str] = []
    real_utime = os.utime

    class FakeTransport:
        def push_media(self, paths):
            events.append("push:" + ",".join(Path(p).name for p in paths))
            return {"pushed": list(paths)}

    monkeypatch.setattr(M, "_open_gallery", lambda *a, **k: [])
    monkeypatch.setattr(M, "_read_ui", lambda transport: "<hierarchy></hierarchy>")
    monkeypatch.setattr(
        M, "photo_tiles",
        lambda xml: [(f"Photo taken on t{i}", (i, i, i + 1, i + 1)) for i in range(len(files))],
    )
    monkeypatch.setattr(M, "_tap_box", lambda transport, box: None)
    monkeypatch.setattr(M, "_confirm_photos", lambda transport, steps, errors, expected_count: True)
    monkeypatch.setattr(M.time, "sleep", lambda s: None)

    def spy_utime(path, times=None, ns=None):
        events.append("utime:" + Path(path).name)
        if ns is not None:
            return real_utime(path, ns=ns)
        return real_utime(path, times=times)

    monkeypatch.setattr(M.os, "utime", spy_utime)

    steps, errors = [], []
    ok = M._attach_photos(transport=FakeTransport(), files=files, steps=steps, errors=errors)

    assert ok is True
    pushes = [e for e in events if e.startswith("push:")]
    utimes = [e for e in events if e.startswith("utime:")]
    # Two pushes: the rest first (no cover), then the cover alone (last) so its
    # gallery entry is the newest and becomes the ad's main photo.
    assert len(pushes) == 2
    assert "cover.jpg" not in pushes[0]
    assert "p0.jpg" in pushes[0] and "p1.jpg" in pushes[0] and "p2.jpg" in pushes[0]
    assert pushes[1] == "push:cover.jpg"
    # The cover's mtime is bumped just before its push and restored afterwards.
    assert utimes == ["utime:cover.jpg", "utime:cover.jpg"]
    i_rest = events.index(pushes[0])
    i_touch = events.index(utimes[0])
    i_cover = events.index(pushes[1])
    assert i_rest < i_touch < i_cover


def test_gallery_confirm_is_done_not_the_nav_add():
    from nextlife.services.bazos_android_publish import gallery_confirm_label

    xml = "<hierarchy>" + "".join(
        [
            _node("Add", bounds="[510,2190][570,2229]"),
            _node("2 photos or videos selected", bounds="[215,2156][248,2226]"),
            _node("Done", bounds="[864,2166][942,2216]"),
        ]
    ) + "</hierarchy>"
    assert gallery_confirm_label(xml) == "Done"


def test_submit_outcome_does_not_treat_a_closed_form_as_published():
    from nextlife.services.bazos_android_publish import submit_outcome

    form = "<hierarchy>" + "".join(
        [
            _node("Ad submitting", bounds="[44,163][350,221]"),
            _node("Location can't be empty", bounds="[77,1964][446,2014]"),
            _node("ADD AD", bounds="[476,1936][604,1976]"),
        ]
    ) + "</hierarchy>"
    assert submit_outcome(form) == "form_open"
    home = "<hierarchy>" + _node("Ads", rid="cz.ackee.bazos:id/bottom_nav_new_ad") + "</hierarchy>"
    assert submit_outcome(home) == "unrecognized"


def test_submit_outcome_overwrite_label_is_not_sms_verification():
    """The 'Overwrite my user profile data' frame must not be misread as an
    SMS-verification step (regression for the bare 'over' marker). It is its own
    pre-submit confirm frame ('confirm_overwrite'), and a genuine SMS/code prompt
    still classifies as verification."""
    from nextlife.services.bazos_android_publish import submit_outcome

    form = "<hierarchy>" + "".join(
        [
            _node("Ad submitting", bounds="[44,163][350,221]"),
            _node(
                "Overwrite my user profile data with the contact data from the ad.",
                bounds="[120,1500][900,1560]",
            ),
            _node("ADD AD", bounds="[476,1936][604,1976]"),
        ]
    ) + "</hierarchy>"
    assert submit_outcome(form) == "confirm_overwrite"
    sms = "<hierarchy>" + _node("Kód z SMS", bounds="[44,163][350,221]") + "</hierarchy>"
    assert submit_outcome(sms) == "sms_verification"


def test_zip_choice_is_a_place_not_the_query():
    from nextlife.services.bazos_android_publish import (
        _zip_choice,
        _zip_miss,
        _zip_queries,
        screen_kind,
    )

    assert _zip_queries("999 99") == ["999 99", "99999"]
    miss = "<hierarchy>" + "".join(
        [
            _node("999 99", bounds="[270,127][1025,259]", cls="android.widget.EditText"),
            _node(
                "Your search for 999 99 did not match any results",
                bounds="[40,700][1040,780]",
            ),
            _node("Use current location", bounds="[132,334][480,381]"),
        ]
    ) + "</hierarchy>"
    assert screen_kind(miss) == "zip"
    plain = (
        "<hierarchy>"
        + _node("Your search for 999 99 did not match any results")
        + _node("Back")
        + "</hierarchy>"
    )
    assert screen_kind(plain) == "zip"
    assert _zip_miss(miss)
    assert _zip_choice(miss, "999 99") is None
    hit = "<hierarchy>" + _node("999 99 Praha", bounds="[44,420][900,500]") + "</hierarchy>"
    assert _zip_choice(hit, "999 99") == (44, 420, 900, 500)


def test_discard_label_is_exact():
    from nextlife.services.bazos_android_publish import discard_label

    xml = "<hierarchy>" + _node("Discard") + _node("SAVE") + "</hierarchy>"
    assert discard_label(xml) == "Discard"
    assert discard_label("<hierarchy>" + _node("CANCEL") + "</hierarchy>") is None
    leave = "<hierarchy>" + "".join(
        [
            _node("Leaving ad"),
            _node("If you leave your draft will be removed, are you sure?"),
            _node("CANCEL"),
            _node("LEAVE"),
        ]
    ) + "</hierarchy>"
    assert discard_label(leave) == "LEAVE"


def test_bare_graphics_card_is_not_rejected_as_a_bad_path(monkeypatch):
    """Lot 130 stores «Grafické karty». That must not be the format error."""
    from nextlife.services import bazos_android_publish as mod

    def boom(*_args, **_kwargs):
        raise AssertionError("phone was leased")

    monkeypatch.setattr(mod, "make_phone_broker_transport", boom)
    result = mod.bazos_android_publish_listing(
        title="Karta",
        description="test",
        price="26000",
        category="Grafické karty",
        dry_run=False,
    )
    assert result["ok"] is False
    assert "раздел/подкатегория" not in result["errors"][0]
    assert "без фото" in result["errors"][0]


def test_live_publish_does_not_lease_the_phone(monkeypatch):
    from nextlife.services import bazos_android_publish as mod

    def boom(*_args, **_kwargs):
        raise AssertionError("phone was leased")

    monkeypatch.setattr(mod, "make_phone_broker_transport", boom)
    result = mod.bazos_android_publish_listing(
        title="Objektiv",
        description="test",
        price="100",
        category="pc/Notebooky",
        dry_run=False,
    )
    assert result["ok"] is False
    assert result["channel"] == "android"
    assert "без фото" in result["errors"][0]
    assert "Устранение" in result["errors"][0]


def test_driver_records_no_success_for_an_unmapped_screen():
    source = (
        Path(__file__).resolve().parents[1] / "src/nextlife/services/bazos_android_publish.py"
    ).read_text(encoding="utf-8")
    assert 'steps.append("submitted")' not in source
    assert "submit screen unrecognized" in source


def test_find_ad_card_and_delete_button_boxes():
    from nextlife.services.bazos_android_publish import (
        find_ad_card_box,
        find_delete_button_box,
        find_confirm_button_box,
    )

    myads_xml = (
        "<hierarchy><node class='android.view.View' clickable='true' bounds='[22,974][529,1571]'>"
        + _node("Koupím / vyměním RTX 3090", bounds="[44,1452][422,1487]")
        + "</node></hierarchy>"
    )
    box = find_ad_card_box(myads_xml, "RTX 3090")
    assert box == (22, 974, 529, 1571)

    detail_xml = (
        "<hierarchy>"
        + _node("", desc="Smazat inzerát", rid="cz.ackee.bazos:id/btn_delete", bounds="[900,100][1000,200]")
        + "</hierarchy>"
    )
    del_box = find_delete_button_box(detail_xml)
    assert del_box == (900, 100, 1000, 200)

    dialog_xml = (
        "<hierarchy>"
        + _node("Opravdu smazat?", bounds="[100,500][900,600]")
        + _node("SMAZAT", bounds="[600,700][800,780]")
        + "</hierarchy>"
    )
    confirm_box = find_confirm_button_box(dialog_xml)
    assert confirm_box == (600, 700, 800, 780)


def test_bazos_android_delete_listing_validation():
    from nextlife.services.bazos_android_publish import bazos_android_delete_listing

    res = bazos_android_delete_listing(title="")
    assert res["ok"] is False
    assert "Не указан заголовок" in res["errors"][0]


def test_voice_marker_visible_detects_the_description_mic():
    from nextlife.services.bazos_android_publish import _voice_marker_visible

    by_text = (
        "<hierarchy>" + _node("Start voice recording", bounds="[926,859][1058,991]") + "</hierarchy>"
    )
    assert _voice_marker_visible(by_text) is True
    via_desc = (
        "<hierarchy>" + _node("", desc="Start voice recording", bounds="[926,859][1058,991]") + "</hierarchy>"
    )
    assert _voice_marker_visible(via_desc) is True
    without = (
        "<hierarchy>" + _node("Location (ZIP)", bounds="[973,1121][1036,1168]") + "</hierarchy>"
    )
    assert _voice_marker_visible(without) is False


def test_fill_public_fields_scrolls_to_the_top_before_typing(monkeypatch):
    """The form is at the bottom (contact section). The function must scroll up
    until the voice marker is on-screen, then type title+description into the
    real Ad-title/Description fields — not the phone/name rows field_roles would
    pick while scrolled to the bottom."""
    import nextlife.services.bazos_android_publish as M

    reads = iter([False, False, True, True, True, True])
    scrolls: list[int] = []
    typed: list[tuple[str, tuple[int, int, int, int]]] = []
    monkeypatch.setattr(M, "_read_ui", lambda transport: "<hierarchy></hierarchy>")
    monkeypatch.setattr(M, "_voice_marker_visible", lambda xml: next(reads))
    monkeypatch.setattr(M, "_scroll_toward_top", lambda transport: scrolls.append(1))
    monkeypatch.setattr(
        M,
        "field_roles",
        lambda xml: {
            "title": {"bounds": (100, 200, 980, 300)},
            "description": {"bounds": (100, 400, 980, 500)},
        },
    )
    monkeypatch.setattr(
        M, "_type_unicode",
        lambda transport, box, value: typed.append((value, box)),
    )
    # The hardened version verifies each type against the UI; pretend both landed.
    monkeypatch.setattr(M, "_form_has_text", lambda transport, prefix, max_scrolls=5: True)
    monkeypatch.setattr(M, "_max_edittext_len", lambda xml: 999)

    steps, errors = [], []
    M._fill_public_fields(transport=None, title="T", description="D", price="1", steps=steps, errors=errors)

    # two swipes to reach the voice marker, then title into the title box and
    # description into the description box — both via the ADBKeyBoard Unicode text
    # op (full diacritics, so no per-key fast/normal speed distinction remains).
    assert scrolls == [1, 1]
    assert typed == [
        ("T", (100, 200, 980, 300)),
        ("D", (100, 400, 980, 500)),
    ]
    assert steps == ["filled title, description (verified)"]
    assert errors == []


def test_type_unicode_keeps_czech_diacritics_via_broker_text_op():
    import nextlife.services.bazos_android_publish as M

    calls: list[tuple] = []

    class _T:
        def _op(self, op, body):
            calls.append((op, body))

        def _text(self, value):
            calls.append(("text", value))

    sample = "zvuková karta šňůrka žluťoučký řetízek"
    M._type_unicode(_T(), (100, 200, 980, 300), sample)

    # focused by a tap, then the exact UTF-8 string committed via the broker text
    # op — every Czech diacritic intact (the old Gboard tap path transliterated
    # them to ASCII, which is why the ad description came out diacritic-free).
    assert ("text", sample) in calls
    assert any(op == "tap" for op, _body in calls)
    committed = [value for op, value in calls if op == "text"]
    assert committed and all(ch in committed[0] for ch in "á š ř ž ň ů ý")


def test_attach_photos_strips_exif_timestamps_from_staging_copies(monkeypatch, tmp_path):
    """EXIF DateTimeOriginal on an ORIGINAL photo must be stripped on staging copies
    so Android MediaStore sorts strictly by push order (cover pushed last -> 1st),
    while never modifying original files on disk."""
    from PIL import Image
    import nextlife.services.bazos_android_publish as M

    cover = tmp_path / "cover_orig.jpg"
    other = tmp_path / "other_proc.jpg"

    img_cover = Image.new("RGB", (64, 48), color=(200, 10, 10))
    exif = img_cover.getexif()
    exif[0x0132] = "2020:01:01 12:00:00"
    exif_ifd = exif.get_ifd(0x8769)
    exif_ifd[0x9003] = "2020:01:01 12:00:00"
    img_cover.save(cover, format="JPEG", exif=exif)

    Image.new("RGB", (64, 48), color=(10, 200, 10)).save(other, format="JPEG")

    pushed_exif_counts: list[tuple[str, int]] = []

    class FakeTransport:
        def push_media(self, paths):
            for p in paths:
                with Image.open(p) as pushed_img:
                    pushed_exif_counts.append((Path(p).name, len(pushed_img.getexif())))
            return {"pushed": [str(p) for p in paths]}

    monkeypatch.setattr(M, "_open_gallery", lambda *a, **k: [])
    monkeypatch.setattr(M, "_read_ui", lambda transport: "<hierarchy></hierarchy>")
    monkeypatch.setattr(
        M, "photo_tiles",
        lambda xml: [(f"Photo taken on t{i}", (i, i, i + 1, i + 1)) for i in range(2)],
    )
    monkeypatch.setattr(M, "_tap_box", lambda transport, box: None)
    monkeypatch.setattr(M, "_confirm_photos", lambda transport, steps, errors, expected_count: True)
    monkeypatch.setattr(M.time, "sleep", lambda s: None)

    ok = M._attach_photos(transport=FakeTransport(), files=[cover, other], steps=[], errors=[])
    assert ok is True
    assert pushed_exif_counts == [("other_proc.jpg", 0), ("00_cover_orig.jpg", 0)]
    # Original on disk keeps its EXIF intact.
    with Image.open(cover) as orig:
        assert len(orig.getexif()) > 0


def test_item_publish_photos_follows_photo_order_over_stale_cover_flag(monkeypatch):
    """photo_order[0] (first photo in UI) wins even when stale cover_photo_id disagrees."""
    from types import SimpleNamespace
    import nextlife.services.bazos_android_publish as M
    import nextlife.media.pipeline as P
    import nextlife.storage.db as DB

    p1 = SimpleNamespace(id="id-1", role="PUBLISH", path="/tmp/p1.jpg")
    p2 = SimpleNamespace(id="id-2", role="PUBLISH", path="/tmp/p2.jpg")
    fake_item = SimpleNamespace(attrs={"cover_photo_id": "id-2", "photo_order": ["id-1", "id-2"]})

    class FakeSession:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass
        def get(self, model, key):
            return fake_item

    monkeypatch.setattr(DB, "get_db_session", lambda: FakeSession())
    monkeypatch.setattr(P, "logical_photo_chains", lambda session, code: [[p1], [p2]])
    monkeypatch.setattr(P, "display_photo_for_chain", lambda ch: ch[0])

    paths = M._item_publish_photos("283")
    assert [p.name for p in paths] == ["p1.jpg", "p2.jpg"]


def test_tap_submit_does_not_treat_open_form_with_bottom_nav_as_published(monkeypatch):
    """Bazos form keeps bottom_nav_new_ad visible while Ad submitting / ADD AD is open."""
    import nextlife.services.bazos_android_publish as M

    open_form_xml = "<hierarchy>" + "".join(
        [
            _node("Ad submitting", bounds="[44,163][350,221]"),
            _node("ADD AD", bounds="[476,1936][604,1976]"),
            _node("Add", rid="cz.ackee.bazos:id/bottom_nav_new_ad", bounds="[440,2180][640,2250]"),
        ]
    ) + "</hierarchy>"

    reads = iter([open_form_xml] * 12)
    monkeypatch.setattr(M, "_read_ui", lambda transport: next(reads))
    monkeypatch.setattr(M, "_tap_visible", lambda transport, text: True)
    monkeypatch.setattr(M.time, "sleep", lambda s: None)

    steps, errors = [], []
    ok = M._tap_submit(transport=None, steps=steps, errors=errors)
    assert ok is False
    assert "ad submitted successfully" not in steps
    assert errors


def test_bazos_sk_zip_falls_back_to_czech_republic_11000():
    from nextlife.services.bazos_android_publish import _zip_choice, _zip_queries

    qs = _zip_queries("148 00", platform="bazos_sk")
    assert qs == ["148 00", "14800", "Česká republika", "11000"]
    cz_row = "<hierarchy>" + _node("Česká republika, 110 00", bounds="[44,300][900,380]") + "</hierarchy>"
    assert _zip_choice(cz_row, "148 00", platform="bazos_sk") == (44, 300, 900, 380)
    assert _zip_choice(cz_row, "148 00", platform="bazos_cz") is None


def test_fill_price_matches_edittext_with_hint_and_verifies_digits(monkeypatch):
    import nextlife.services.bazos_android_publish as M

    price_xml = "<hierarchy>" + "".join(
        [
            _node("Price", bounds="[44,300][1036,440]", cls="android.widget.EditText"),
            _node("Choose another option", bounds="[731,450][1036,520]"),
        ]
    ) + "</hierarchy>"
    ops: list[tuple[str, dict | None]] = []

    class _T:
        def _op(self, op, body=None):
            ops.append((op, body))
            return {}

        def _text(self, value):
            ops.append(("text", {"value": value}))

    reads = iter([price_xml, price_xml, price_xml, price_xml, price_xml.replace("Price", "32")])
    monkeypatch.setattr(M, "_read_ui", lambda tr: next(reads, price_xml.replace("Price", "32")))
    monkeypatch.setattr(M, "_scroll_toward_top", lambda tr: None)
    monkeypatch.setattr(M.time, "sleep", lambda s: None)

    steps, errors = [], []
    M._fill_price(_T(), price="31.96", steps=steps, errors=errors)
    assert errors == []
    assert steps == ["filled price (32)"]
    assert ("text", {"value": "32"}) in ops


def test_extract_submitted_url_reads_share_sheet_without_stale_search(monkeypatch):
    import nextlife.services.bazos_android_publish as M

    done_xml = "<hierarchy>" + _node("SHARE", bounds="[200,800][800,900]") + "</hierarchy>"
    share_xml = "<hierarchy>" + _node(
        "https://pc.bazos.sk/inzerat/198205580/m-audio-mobilepre-usb-zvukova-karta.php",
        bounds="[100,1400][900,1500]",
    ) + "</hierarchy>"
    state = {"phase": "done"}
    back_calls = []

    class _T:
        def _tap_selector(self, sel):
            assert sel == "text=SHARE"
            state["phase"] = "share"

        def _op(self, op, body=None):
            if op == "keyevent":
                back_calls.append(body)
            return {"xml": done_xml if state["phase"] == "done" else share_xml}

        def _wake(self):
            return None

    monkeypatch.setattr(M.time, "sleep", lambda _s: None)
    steps: list[str] = []
    got = M._extract_submitted_url(_T(), steps)
    assert got == "https://pc.bazos.sk/inzerat/198205580/m-audio-mobilepre-usb-zvukova-karta.php"
    assert back_calls == [{"keycode": 4}]


def test_find_published_bazos_url_skips_stale_dates(monkeypatch):
    import httpx
    import nextlife.services.bazos_android_publish as M

    stale_html = """
    <div class="inzeraty">
      <div class="inzeratynadpis">
        <h2 class="nadpis"><a href="https://hudba.bazos.sk/inzerat/198089923/old.php">Predám zvukovú kartu M-audio Mobilepre</a></h2>
        <span class="velikost10"> - [1.11. 2020]</span>
      </div>
    </div>
    """

    class _Resp:
        status_code = 200
        text = stale_html

    monkeypatch.setattr(M.time, "sleep", lambda _s: None)
    monkeypatch.setattr(httpx, "get", lambda url, **_kw: _Resp())
    assert M._find_published_bazos_url("M-AUDIO MobilePre USB zvuková karta", platform="bazos_sk") == ""
