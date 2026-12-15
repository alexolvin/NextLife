"""Phase 2 §2.1–2.2 — ON_MODERATION cycle and closed-loop confirmation.

TZ .agent/PLAN-publish-2026-12-15.md, Фаза 2:
- PUBLISHED только когда площадка сама вернула живое объявление (§2.1);
- модерация Aukro → ON_MODERATION + цепочка re-poll job'ов VERIFY_LISTING_LIVE (§2.2);
- цепочка завершается PUBLISHED или FAILED; задержки — из именованных констант.
"""

import time
import urllib.request
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select

from nextlife.core.status import ItemStatus, ListingStatus
from nextlife.jobs.manager import create_job
from nextlife.jobs.worker import process_one_job
from nextlife.jobs.worker_handlers import (
    MODERATION_MAX_ATTEMPTS,
    MODERATION_POLL_INTERVAL_S,
)
from nextlife.storage.db import get_db_session
from nextlife.storage.models import Item, Job, Listing

CODES = ("911", "912", "913", "914", "915", "916", "917")


def _cleanup(session) -> None:
    session.query(Job).filter(Job.payload["item_code"].astext.in_(CODES)).delete()
    session.query(Listing).filter(Listing.item_code.in_(CODES)).delete()
    session.query(Item).filter(Item.code.in_(CODES)).delete()
    session.query(Job).filter(Job.state.in_(("PENDING", "QUEUED", "RUNNING"))).delete()
    session.commit()


def _make_listing(session, code: str, **kwargs) -> Listing:
    session.query(Item).filter(Item.code == code).delete()
    session.flush()
    item = Item(
        code=code,
        title=f"Idem test {code}",
        kind="SELL",
        category_key="elektro",
        condition_key="used",
        status="READY_FOR_SALE",
    )
    session.add(item)
    session.flush()
    listing = Listing(
        item_code=code,
        marketplace_key="aukro_cz",
        price=Decimal("500"),
        currency="CZK",
        price_base=Decimal("500"),
        title=f"Idem test listing {code}",
        description="Описание для модерации",
        **kwargs,
    )
    session.add(listing)
    session.flush()
    return listing


def _verify_jobs(session, state: str = "PENDING") -> list[Job]:
    return session.scalars(
        select(Job).where(Job.kind == "VERIFY_LISTING_LIVE", Job.state == state)
    ).all()


def test_moderation_constants_are_named():
    """Тайминг re-poll объявлен один раз как именованные константы (RULES)."""
    assert MODERATION_POLL_INTERVAL_S == 900
    assert MODERATION_MAX_ATTEMPTS == 16


def test_publish_moderation_goes_on_moderation_and_schedules_poll(monkeypatch):
    """Модерация Aukro → ON_MODERATION + опрос через 900 c, а не PUBLISHED."""
    import nextlife.services.aukro_android_publish as aukro_mod

    monkeypatch.setattr(
        aukro_mod,
        "aukro_android_publish_listing",
        lambda **kwargs: {"ok": True, "on_moderation": True, "external_id": "555"},
    )

    with get_db_session() as session:
        _cleanup(session)
        listing = _make_listing(session, "911", status=ListingStatus.APPROVED.value)
        job = create_job(
            session,
            "PUBLISH_LISTING",
            {"listing_id": listing.id, "item_code": "911", "marketplace_key": "aukro_cz"},
            idempotency_key=f"mod-publish:{listing.id}",
        )
        session.commit()

        assert process_one_job(session) is True

        session.expire_all()
        assert session.get(Job, job.id).state == "DONE"
        stored = session.get(Listing, listing.id)
        assert stored.status == ListingStatus.ON_MODERATION.value
        assert stored.external_id == "555"
        assert not stored.external_url

        polls = _verify_jobs(session)
        assert len(polls) == 1
        poll = polls[0]
        assert poll.payload["attempt"] == 1
        assert poll.idempotency_key == f"moderation-poll:{listing.id}:1"
        delta = (poll.run_after - datetime.now(UTC)).total_seconds()
        assert MODERATION_POLL_INTERVAL_S - 10 <= delta <= MODERATION_POLL_INTERVAL_S + 1
        _cleanup(session)


def test_repoll_confirms_published_when_marketplace_live(monkeypatch):
    """ON_MODERATION → PUBLISHED, когда страница объявления живая (§2.1)."""
    import nextlife.services.listings_reconcile as reconcile_mod

    monkeypatch.setattr(
        reconcile_mod,
        "fetch_marketplace_listing_feedback",
        lambda url, key=None: {"is_live": True, "price": 500, "currency": "CZK", "title": "Live"},
    )

    with get_db_session() as session:
        _cleanup(session)
        listing = _make_listing(
            session,
            "912",
            status=ListingStatus.ON_MODERATION.value,
            external_url="https://www.aukro.cz/inzerat/912",
        )
        create_job(
            session,
            "VERIFY_LISTING_LIVE",
            {
                "listing_id": listing.id,
                "item_code": "912",
                "marketplace_key": "aukro_cz",
                "attempt": 1,
            },
            idempotency_key=f"mod-confirm:{listing.id}",
        )
        session.commit()

        assert process_one_job(session) is True

        session.expire_all()
        stored = session.get(Listing, listing.id)
        assert stored.status == ListingStatus.PUBLISHED.value
        assert stored.published_at is not None
        assert stored.first_published_at is not None
        evidence = stored.publish_evidence or {}
        assert evidence["marketplace_feedback"]["verified"] is True
        item = session.get(Item, "912")
        assert item.status == ItemStatus.PUBLISHED.value
        assert _verify_jobs(session) == [], "подтверждённое объявление не опрашивает снова"
        _cleanup(session)


def test_repoll_reschedules_while_marketplace_still_moderates(monkeypatch):
    """Ещё модерация → следующий опрос с attempt+1; статус не меняется."""
    import nextlife.services.listings_reconcile as reconcile_mod

    monkeypatch.setattr(
        reconcile_mod,
        "fetch_marketplace_listing_feedback",
        lambda url, key=None: {"is_live": False, "moderation": True},
    )

    with get_db_session() as session:
        _cleanup(session)
        listing = _make_listing(
            session,
            "913",
            status=ListingStatus.ON_MODERATION.value,
            external_url="https://www.aukro.cz/inzerat/913",
        )
        create_job(
            session,
            "VERIFY_LISTING_LIVE",
            {
                "listing_id": listing.id,
                "item_code": "913",
                "marketplace_key": "aukro_cz",
                "attempt": 3,
            },
            idempotency_key=f"mod-repoll3:{listing.id}",
        )
        session.commit()

        assert process_one_job(session) is True

        session.expire_all()
        stored = session.get(Listing, listing.id)
        assert stored.status == ListingStatus.ON_MODERATION.value
        evidence = stored.publish_evidence or {}
        assert evidence["moderation_poll"]["attempt"] == 3
        polls = _verify_jobs(session)
        assert len(polls) == 1
        assert polls[0].payload["attempt"] == 4
        assert polls[0].idempotency_key == f"moderation-poll:{listing.id}:4"
        delta = (polls[0].run_after - datetime.now(UTC)).total_seconds()
        assert MODERATION_POLL_INTERVAL_S - 10 <= delta <= MODERATION_POLL_INTERVAL_S + 1
        _cleanup(session)


def test_repoll_gives_up_after_max_attempts(monkeypatch):
    """Потолок MODERATION_MAX_ATTEMPTS → FAILED с причиной от площадки."""
    import nextlife.services.listings_reconcile as reconcile_mod

    monkeypatch.setattr(
        reconcile_mod,
        "fetch_marketplace_listing_feedback",
        lambda url, key=None: {"is_live": False},
    )

    with get_db_session() as session:
        _cleanup(session)
        listing = _make_listing(
            session,
            "914",
            status=ListingStatus.ON_MODERATION.value,
            external_url="https://www.aukro.cz/inzerat/914",
        )
        job = create_job(
            session,
            "VERIFY_LISTING_LIVE",
            {
                "listing_id": listing.id,
                "item_code": "914",
                "marketplace_key": "aukro_cz",
                "attempt": MODERATION_MAX_ATTEMPTS,
            },
            idempotency_key=f"mod-giveup:{listing.id}",
        )
        session.commit()

        assert process_one_job(session) is True

        session.expire_all()
        assert session.get(Job, job.id).state == "FAILED"
        stored = session.get(Listing, listing.id)
        assert stored.status == ListingStatus.FAILED.value
        assert f"{MODERATION_MAX_ATTEMPTS} проверок" in (stored.last_error_text or "")
        assert _verify_jobs(session) == [], "потолок попыток не планирует ещё один опрос"
        _cleanup(session)


def test_stale_poll_on_confirmed_listing_is_noop():
    """Опрос, заставший объявление не в ON_MODERATION, ничего не меняет."""
    with get_db_session() as session:
        _cleanup(session)
        listing = _make_listing(
            session,
            "915",
            status=ListingStatus.PUBLISHED.value,
            external_url="https://www.aukro.cz/inzerat/915",
        )
        job = create_job(
            session,
            "VERIFY_LISTING_LIVE",
            {
                "listing_id": listing.id,
                "item_code": "915",
                "marketplace_key": "aukro_cz",
                "attempt": 1,
            },
            idempotency_key=f"mod-stale:{listing.id}",
        )
        session.commit()

        assert process_one_job(session) is True

        session.expire_all()
        assert session.get(Job, job.id).state == "DONE"
        assert session.get(Listing, listing.id).status == ListingStatus.PUBLISHED.value
        assert _verify_jobs(session) == []
        _cleanup(session)


def test_aukro_moderation_banner_is_detected(monkeypatch):
    """Баннер «Nabídka bude ... dostupná» = страница есть, живости ещё нет."""
    import nextlife.services.listings_reconcile as reconcile_mod

    html = (
        "<html><body><script>var x = 1;</script>"
        "<div>Nabídka bude během chvíle dostupná</div></body></html>"
    )

    class _FakeResp:
        status = 200

        def read(self):
            return html.encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: _FakeResp())
    feedback = reconcile_mod.fetch_marketplace_listing_feedback(
        "https://www.aukro.cz/inzerat/917", "aukro_cz"
    )
    assert feedback["is_live"] is False
    assert feedback.get("moderation") is True


def test_publish_without_live_confirmation_fails(monkeypatch):
    """Регрессия §2.1: res.ok больше не означает PUBLISHED — нет живой страницы, есть FAILED."""
    import nextlife.services.aukro_android_publish as aukro_mod
    import nextlife.services.listings_reconcile as reconcile_mod

    monkeypatch.setattr(
        aukro_mod,
        "aukro_android_publish_listing",
        lambda **kwargs: {
            "ok": True,
            "final_url": "https://www.aukro.cz/inzerat/916",
            "external_id": "916",
        },
    )
    monkeypatch.setattr(
        reconcile_mod,
        "fetch_marketplace_listing_feedback",
        lambda url, key=None: {"is_live": False},
    )
    monkeypatch.setattr(time, "sleep", lambda s: None)

    with get_db_session() as session:
        _cleanup(session)
        listing = _make_listing(session, "916", status=ListingStatus.APPROVED.value)
        job = create_job(
            session,
            "PUBLISH_LISTING",
            {"listing_id": listing.id, "item_code": "916", "marketplace_key": "aukro_cz"},
            idempotency_key=f"mod-nolive:{listing.id}",
        )
        session.commit()

        assert process_one_job(session) is True

        session.expire_all()
        assert session.get(Job, job.id).state == "FAILED"
        stored = session.get(Listing, listing.id)
        assert stored.status == ListingStatus.FAILED.value
        assert "не найдено" in (stored.last_error_text or "")
        assert stored.external_url == "https://www.aukro.cz/inzerat/916"
        _cleanup(session)