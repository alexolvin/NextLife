"""Regression tests for Aukro Android publishing & closed-loop feedback guards."""

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from nextlife.services.aukro_android_publish import (
    _type_ascii_keyevents,
    aukro_android_publish_listing,
    find_aukro_live_offer,
    prepare_aukro_description,
    verify_aukro_description_complete,
)
from nextlife.services.listings_reconcile import check_url_is_live


def test_aukro_decimal_price_not_dot_stripped_and_no_search_url_fallback(tmp_path):
    """'799.00' must include 6% fee -> '850' (never '79900'/'85000'), and unverified offers must fail."""
    typed_values: list[str] = []

    class _FakeTransport:
        lease_max_duration_s = 600

        def begin(self, platform: str, priority: str = "background") -> None:
            assert platform == "aukro_cz"

        def open_app(self) -> None:
            return None

        def screenshot(self, dest) -> None:
            dest.write_bytes(b"png")

        def _op(self, op: str, params=None) -> None:
            if op == "keyevent" and params and 7 <= params.get("keycode", 0) <= 16:
                typed_values.append(str(params["keycode"] - 7))

        def _text(self, value: str) -> None:
            return None

        def push_media(self, files) -> None:
            return None

        def end(self) -> None:
            return None

    with (
        patch("nextlife.services.aukro_android_publish.make_phone_broker_transport", return_value=_FakeTransport()),
        patch("nextlife.services.aukro_android_publish._photo_files", return_value=[]),
        patch("nextlife.services.aukro_android_publish._tsv_boxes", return_value=[]),
        patch("nextlife.services.aukro_android_publish._ocr_screen", return_value="Nabidka"),
        patch("nextlife.services.aukro_android_publish.find_aukro_live_offer", return_value=("", "")),
        patch("nextlife.services.aukro_android_publish.time.sleep", return_value=None),
    ):
        res = aukro_android_publish_listing(
            title="Mobile Pre M-AUDIO zvuková karta",
            description="Zvuková karta USB",
            price="799.00",
            category="electronics",
            dry_run=False,
            item_code="283",
            evidence_dir=tmp_path,
        )

    assert "".join(typed_values) == "850"
    assert res["ok"] is False
    assert not res["final_url"]
    assert any("Устранение:" in err for err in res["errors"])


def test_aukro_unknown_platform_returns_actionable_russian_error():
    """422 Unknown platform from PhoneBroker produces clear Russian reason and remedy."""
    fake = MagicMock()
    fake.begin.side_effect = RuntimeError("phonebroker lease rejected (422): Unknown platform: aukro_cz")

    with (
        patch("nextlife.services.aukro_android_publish.make_phone_broker_transport", return_value=fake),
        patch("nextlife.services.aukro_android_publish._photo_files", return_value=[]),
    ):
        res = aukro_android_publish_listing(
            title="Mobile Pre M-AUDIO zvuková karta",
            description="Zvuková karta USB",
            price="899.00",
            category="electronics",
            dry_run=False,
            item_code="283",
        )

    assert res["ok"] is False
    assert "Unknown platform: aukro_cz" in res["errors"][0]
    assert "cz.aukro.twa" in res["errors"][0]
    assert "Устранение:" in res["errors"][0]


def test_aukro_search_results_url_rejected_by_live_check():
    """Search results pages must never pass check_url_is_live as published ads."""
    assert check_url_is_live("https://aukro.cz/vysledky-vyhledavani?text=Mobile+Pre") is False


def test_find_aukro_live_offer_rejects_mismatched_title_and_price():
    """Search lookup must not pick another seller's MkII offer at 800 Kč instead of our 850 Kč offer."""
    html = (
        b'<a href="/zvukova-karta-m-audio-mobilepre-mkii-7141857225">MkII</a>'
        b'<a href="/m-audio-mobile-pre-zvukova-karta-7143993507">Mine</a>'
    )

    class _Resp:
        status = 200

        def read(self):
            return html

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_feedback(url: str, mk: str):
        if "7141857225" in url:
            return {"is_live": True, "title": "Zvuková karta - M-Audio MobilePre MkII", "price": Decimal("800")}
        return {"is_live": True, "title": "M-audio mobile pre zvukova karta", "price": Decimal("850")}

    with (
        patch("nextlife.services.aukro_android_publish.urllib.request.urlopen", return_value=_Resp()),
        patch("nextlife.services.aukro_android_publish.fetch_marketplace_listing_feedback", side_effect=fake_feedback),
        patch("nextlife.services.aukro_android_publish.time.sleep", return_value=None),
    ):
        url, item_id = find_aukro_live_offer("M-audio mobile pre zvukova karta", expected_price="850", max_retries=1)

    assert item_id == "7143993507"
    assert url == "https://aukro.cz/m-audio-mobile-pre-zvukova-karta-7143993507"


def test_aukro_description_preserves_paragraphs_and_rejects_truncation():
    """Multiline Czech description must preserve paragraphs, strip external URLs, and reject truncation."""
    raw = "Prvni odstavec s textem.\r\n\r\nMoznosti vyuziti:\r\n• Nahravani\r\n• Manual: https://www.fullcompass.com/common/files/5529-MobilepreUSBManual.pdf"
    prepped_full = prepare_aukro_description(raw, max_len=5000, ascii_fold=False)
    assert "\n\n" in prepped_full
    assert "https://" not in prepped_full
    assert "5529-MobilepreUSBManual.pdf" in prepped_full

    prepped = prepare_aukro_description(raw, max_len=5000)
    assert "- Nahravani\n- Manual: 5529-MobilepreUSBManual.pdf" in prepped
    verify_aukro_description_complete(raw, prepped_full, max_len=5000)
    verify_aukro_description_complete(raw, prepped, max_len=5000)

    with pytest.raises(ValueError, match="обрезано"):
        verify_aukro_description_complete(raw * 10, prepped[:50], max_len=5000)
    with pytest.raises(ValueError, match="абзацы"):
        verify_aukro_description_complete(raw, raw.replace("\r\n", " "), max_len=5000)

    sent_codes: list[int] = []

    class _Dummy:
        def _op(self, op, params=None):
            if op == "keyevent":
                sent_codes.append(params["keycode"])

    _type_ascii_keyevents(_Dummy(), prepped, preserve_newlines=True)
    assert 66 in sent_codes
