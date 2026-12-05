"""Tests for closed-loop marketplace feedback extraction and reconciliation.

Verifies:
- Accurate extraction of live price, currency, duration/ending time, title from Aukro and Bazos HTML.
- Updating listing price and expires_at strictly from verified marketplace feedback.
- Protection against discrepancies between system state and live marketplace ad.
"""

import urllib.error
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

from sqlalchemy import select

from nextlife.api.ui_labels import ui_return_url
from nextlife.services.listings_reconcile import (
    check_url_is_live,
    fetch_marketplace_listing_feedback,
    reconcile_listings_with_marketplaces,
)
from nextlife.storage.db import get_db_session
from nextlife.storage.models import Job, Listing


def test_fetch_aukro_feedback_parsing():
    sample_aukro_html = """
    <!DOCTYPE html>
    <html>
      <head>
        <script>
          window.__INITIAL_STATE__ = {
            "item": {
              "id": 7142621635,
              "name": "Mobile Pre M-AUDIO zvuková karta",
              "buyNowPrice": {"amount": 899, "currency": "CZK"},
              "endingTime": "2030-01-15T12:00:00+00:00"
            }
          };
        </script>
      </head>
      <body>
        <div>Aukro Item Details</div>
      </body>
    </html>
    """

    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.read.return_value = sample_aukro_html.encode("utf-8")
    mock_resp.__enter__.return_value = mock_resp

    with patch("urllib.request.urlopen", return_value=mock_resp):
        res = fetch_marketplace_listing_feedback(
            "https://aukro.cz/mobile-pre-m-audio-zvukova-karta-7142621635",
            marketplace_key="aukro_cz",
        )

    assert res["is_live"] is True
    assert res["price"] == Decimal("899")
    assert res["currency"] == "CZK"
    assert res["title"] == "Mobile Pre M-AUDIO zvuková karta"
    assert res["expires_at"] is not None
    assert res["expires_at"].year == 2030
    assert res["expires_at"].month == 1
    assert res["expires_at"].day == 15


def test_fetch_bazos_feedback_parsing():
    sample_bazos_html = """
    <!DOCTYPE html>
    <html>
      <body>
        <h1 class="nadpis">Lenovo ThinkPad P14s</h1>
        <table class="listatit">
          <tr><td>Cena:</td><td><b> 29 800 Kč</b></td></tr>
        </table>
        <div>inzeratydet</div>
      </body>
    </html>
    """

    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.read.return_value = sample_bazos_html.encode("utf-8")
    mock_resp.__enter__.return_value = mock_resp

    with patch("urllib.request.urlopen", return_value=mock_resp):
        res = fetch_marketplace_listing_feedback(
            "https://pc.bazos.cz/inzerat/223303840/lenovo-p14s.php",
            marketplace_key="bazos_cz",
        )

    assert res["is_live"] is True
    assert res["price"] == Decimal("29800")
    assert res["currency"] == "CZK"
    assert res["title"] == "Lenovo ThinkPad P14s"


def test_reconcile_updates_listing_from_live_feedback():
    from nextlife.services.lot_creation import create_item_and_lot

    with get_db_session() as session:
        created = create_item_and_lot(
            session=session,
            title="Test Synth For Reconcile",
            category_key="general",
            price=Decimal("1500.00"),
        )
        item_code = created["item_code"]

        listing = Listing(
            item_code=item_code,
            marketplace_key="aukro_cz",
            price=Decimal("1500.00"),
            currency="CZK",
            price_base=Decimal("1500.00"),
            status="PUBLISHED",
            external_url="https://aukro.cz/test-synth-7999999999",
            expires_at=datetime(2027, 1, 1, tzinfo=UTC),
        )
        session.add(listing)
        session.flush()

        feedback_data = {
            "is_live": True,
            "price": Decimal("1199.00"),
            "currency": "CZK",
            "expires_at": datetime(2026, 12, 5, 12, 0, tzinfo=UTC),
            "title": "Test Synth Verified",
            "url": "https://aukro.cz/test-synth-7999999999",
            "verified_at": datetime.now(UTC).isoformat(),
        }

        with patch("nextlife.services.listings_reconcile.fetch_marketplace_listing_feedback", return_value=feedback_data):
            stats = reconcile_listings_with_marketplaces(session, item_code=item_code)

        session.commit()

    with get_db_session() as session:
        from sqlalchemy import select
        reconciled = session.scalar(
            select(Listing).where(Listing.item_code == item_code, Listing.marketplace_key == "aukro_cz")
        )
        assert reconciled is not None
        assert reconciled.status == "PUBLISHED"
        assert reconciled.price == Decimal("1199.00")
        assert reconciled.expires_at == datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
        assert reconciled.publish_evidence.get("marketplace_feedback") is not None
        assert reconciled.publish_evidence["marketplace_feedback"]["verified"] is True
        assert reconciled.publish_evidence["marketplace_feedback"]["price"] == 1199.0


def _mock_html(html: str) -> MagicMock:
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.read.return_value = html.encode("utf-8")
    mock_resp.__enter__.return_value = mock_resp
    return mock_resp


def test_fetch_aukro_ended_page_is_not_live():
    sample = """
    <html><body>
      <span>Ukončeno v pondělí 30. 11. 2026, 05:10:58</span>
      <div>Nabídka už bohužel skončila, ale níže jsme vám našli pár podobných.</div>
      <script>
        {"name":"Mobile Pre M-AUDIO zvuková karta",
         "buyNowPrice":{"amount":899,"currency":"CZK"},
         "endingTime":"2026-11-30T05:10:58+01:00",
         "endingTimeText":"Nabídka skončila"}
      </script>
    </body></html>
    """
    with patch("urllib.request.urlopen", return_value=_mock_html(sample)):
        res = fetch_marketplace_listing_feedback(
            "https://aukro.cz/mobile-pre-m-audio-zvukova-karta-7142621635",
            marketplace_key="aukro_cz",
        )
    assert res["is_live"] is False
    assert res["ended"] is True
    assert "error" not in res
    assert res["expires_at"] is not None
    assert res["expires_at"].year == 2026
    assert res["expires_at"].month == 11
    assert res["expires_at"].day == 30


def test_fetch_aukro_past_ending_time_without_banner_is_not_live():
    sample = """
    <html><body><div>Aukro Item Details</div>
      <script>{"endingTime":"2020-01-01T00:00:00+00:00","name":"Old offer"}</script>
    </body></html>
    """
    with patch("urllib.request.urlopen", return_value=_mock_html(sample)):
        res = fetch_marketplace_listing_feedback(
            "https://aukro.cz/old-offer-1",
            marketplace_key="aukro_cz",
        )
    assert res["is_live"] is False
    assert res["ended"] is True


def test_fetch_aukro_ukoncen_word_with_future_term_stays_live():
    sample = """
    <html><body><p>Záruka ukončeno v textu popisu. Nabídka není aktivní v nápovědě.</p>
      <script>{"endingTime":"2030-01-15T12:00:00+00:00","buyNowPrice":{"amount":10,"currency":"CZK"},"name":"Live"}</script>
    </body></html>
    """
    with patch("urllib.request.urlopen", return_value=_mock_html(sample)):
        res = fetch_marketplace_listing_feedback(
            "https://aukro.cz/live-offer-2",
            marketplace_key="aukro_cz",
        )
    assert res["is_live"] is True
    assert res["price"] == Decimal("10")
    assert res["title"] == "Live"


def test_check_url_treats_network_error_as_still_live_and_ended_page_as_down():
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("timed out")):
        assert check_url_is_live("https://aukro.cz/live-offer-3") is True
    ended = "<html><body>Nabídka už bohužel skončila</body></html>"
    with patch("urllib.request.urlopen", return_value=_mock_html(ended)):
        assert check_url_is_live("https://aukro.cz/ended-offer-3") is False


def test_ui_return_url_keeps_notice_before_hash():
    url = ui_return_url(
        "/ui/stock/283#listings",
        "/ui/listings",
        notice="reconciled",
        live=0,
        expired=1,
        failed=0,
    )
    assert url == "/ui/stock/283?notice=reconciled&live=0&expired=1&failed=0#listings"
    forbidden = ui_return_url(
        "/ui/stock/283#listings",
        "/ui/listings/abc",
        notice="delete_forbidden",
        reason="Нельзя удалить",
    )
    assert forbidden.startswith("/ui/stock/283?")
    assert "#listings" in forbidden
    assert forbidden.index("notice=") < forbidden.index("#listings")


def _add_aukro(session, title: str, **fields):
    from nextlife.services.lot_creation import create_item_and_lot

    created = create_item_and_lot(
        session=session,
        title=title,
        category_key="general",
        price=Decimal("1500.00"),
    )
    listing = Listing(
        item_code=created["item_code"],
        marketplace_key="aukro_cz",
        price=Decimal("1500.00"),
        currency="CZK",
        price_base=Decimal("1500.00"),
        status="PUBLISHED",
        external_url="https://aukro.cz/test-ended-7999999998",
        expires_at=datetime(2027, 1, 1, tzinfo=UTC),
        auto_relist=True,
        **fields,
    )
    session.add(listing)
    session.flush()
    return created["item_code"], listing.id


def test_reconcile_marks_ended_offer_expired_without_relist():
    with get_db_session() as session:
        item_code, listing_id = _add_aukro(session, "Ended Synth Reconcile")
        session.commit()

    ended = {
        "is_live": False,
        "ended": True,
        "expires_at": datetime(2026, 11, 30, 4, 10, 58, tzinfo=UTC),
        "title": "Ended Synth",
        "url": "https://aukro.cz/test-ended-7999999998",
    }
    with get_db_session() as session:
        with patch(
            "nextlife.services.listings_reconcile.fetch_marketplace_listing_feedback",
            return_value=ended,
        ):
            stats = reconcile_listings_with_marketplaces(session, item_code=item_code)
        session.commit()

    assert stats["expired"] == 1
    assert stats["live"] == 0
    assert stats["failed"] == 0
    with get_db_session() as session:
        row = session.get(Listing, listing_id)
        assert row is not None
        assert row.status == "EXPIRED"
        assert row.price == Decimal("1500.00")
        assert row.expires_at == datetime(2026, 11, 30, 4, 10, 58, tzinfo=UTC)
        feedback = row.publish_evidence["marketplace_feedback"]
        assert feedback["verified"] is False
        assert feedback["ended"] is True
        jobs = session.scalars(select(Job).where(Job.kind == "RELIST_LISTING")).all()
        assert all((job.payload or {}).get("listing_id") != listing_id for job in jobs)


def test_reconcile_keeps_status_when_marketplace_does_not_answer():
    with get_db_session() as session:
        item_code, listing_id = _add_aukro(session, "Unreachable Synth Reconcile")
        session.commit()

    with get_db_session() as session:
        with patch(
            "nextlife.services.listings_reconcile.fetch_marketplace_listing_feedback",
            return_value={"is_live": False, "error": "Площадка не ответила. Повторите ревизию.", "url": "x"},
        ):
            stats = reconcile_listings_with_marketplaces(session, item_code=item_code)
        session.commit()

    assert stats["failed"] == 1
    assert stats["expired"] == 0
    with get_db_session() as session:
        row = session.get(Listing, listing_id)
        assert row.status == "PUBLISHED"
        assert row.price == Decimal("1500.00")
        assert "Повторите ревизию" in (row.last_error_text or "")


def test_reconcile_past_live_expiry_is_expired_and_price_stays():
    with get_db_session() as session:
        item_code, listing_id = _add_aukro(session, "Past Live Synth Reconcile")
        session.commit()

    feedback = {
        "is_live": True,
        "price": Decimal("10.00"),
        "currency": "CZK",
        "expires_at": datetime(2020, 1, 1, tzinfo=UTC),
        "title": "Past",
        "url": "https://aukro.cz/test-ended-7999999998",
    }
    with get_db_session() as session:
        with patch(
            "nextlife.services.listings_reconcile.fetch_marketplace_listing_feedback",
            return_value=feedback,
        ):
            reconcile_listings_with_marketplaces(session, item_code=item_code)
        session.commit()

    with get_db_session() as session:
        row = session.get(Listing, listing_id)
        assert row.status == "EXPIRED"
        assert row.price == Decimal("1500.00")


def test_fetch_annonce_feedback_parsing_and_404():
    sample_annonce_html = """
    <html><head>
      <script type="application/ld+json">
      {
        "@type": "ItemPage",
        "mainEntity": {
          "@type": "Product",
          "name": "Mobile Pre M-AUDIO",
          "offers": {
            "validThrough": "2027-02-12T00:00:00.000+01:00",
            "priceSpecification": {"minPrice": 79900.0, "maxPrice": 79900.0, "priceCurrency": "CZK"}
          }
        }
      }
      </script>
    </head><body>
      <strong class="sticker"><span>79&nbsp;900 Kč</span></strong>
    </body></html>
    """
    with patch("urllib.request.urlopen", return_value=_mock_html(sample_annonce_html)):
        res = fetch_marketplace_listing_feedback(
            "https://www.annonce.cz/inzerat/mobile-pre-m-audio-preamp-90145337-wcrqdc.html",
            marketplace_key="annonce_cz",
        )
    assert res["is_live"] is True
    assert res["price"] == Decimal("79900")
    assert res["currency"] == "CZK"
    assert res["title"] == "Mobile Pre M-AUDIO"
    assert res["expires_at"] is not None
    assert res["expires_at"].year == 2027

    err_404 = urllib.error.HTTPError(
        "https://www.annonce.cz/inzerat/missing-90145337-wcrqdc.html",
        404,
        "Not Found",
        {},
        None,
    )
    with patch("urllib.request.urlopen", side_effect=err_404):
        assert check_url_is_live("https://www.annonce.cz/inzerat/missing-90145337-wcrqdc.html") is False
