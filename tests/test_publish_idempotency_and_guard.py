"""Phase 1 publish protection: idempotency, duplicate guard, batch counters.

TZ .agent/PLAN-publish-2026-12-15.md, Фаза 1 (пункты 1.1–1.6):
- повторный прогон PUBLISH_LISTING job = no-op (телефон не дёргался);
- guard от дублей видит PENDING job'ы и вызывается из create_publish_batch;
- get_batch_summary / _check_batch_completion считают счётчики по DONE;
- дефект batch-check не откатывает уже закоммиченный DONE.
"""

import logging
import uuid
from decimal import Decimal

from sqlalchemy import select

from nextlife.core.status import ListingStatus
from nextlife.jobs.manager import create_job, create_publish_batch, get_batch_summary
from nextlife.jobs.worker import process_one_job
from nextlife.storage.db import get_db_session
from nextlife.storage.models import Item, Job, Listing

CODES = ("901", "902", "903", "904", "905", "906", "907", "908")


def _cleanup(session) -> None:
    session.query(Job).filter(Job.payload["item_code"].astext.in_(CODES)).delete()
    session.query(Listing).filter(Listing.item_code.in_(CODES)).delete()
    session.query(Item).filter(Item.code.in_(CODES)).delete()
    # Stale active jobs from other test files (e.g. the 777 batch job left by
    # test_listing_categories_and_navigation.py) would be picked up by
    # process_one_job ahead of this file's jobs — same reason the navigation
    # test deletes its own stale jobs.
    session.query(Job).filter(Job.state.in_(("PENDING", "QUEUED", "RUNNING"))).delete()
    session.commit()


def _make_listing(session, code: str, marketplace: str = "aukro_cz", **kwargs) -> Listing:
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
        marketplace_key=marketplace,
        price=Decimal("500"),
        currency="CZK",
        price_base=Decimal("500"),
        title=f"Idem test listing {code}",
        description="Описание для идемпотентности",
        **kwargs,
    )
    session.add(listing)
    session.flush()
    return listing


def _patch_phone(monkeypatch, calls: list) -> None:
    """Record every call to the Aukro phone-publish service."""
    import nextlife.services.aukro_android_publish as aukro_mod

    def _fake_publish(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "final_url": "https://www.aukro.cz/inzerat/1", "external_id": "1"}

    monkeypatch.setattr(aukro_mod, "aukro_android_publish_listing", _fake_publish)


def test_repeated_publish_job_is_noop_and_phone_not_called(monkeypatch):
    """Re-running a PUBLISH_LISTING job on a published offer skips the phone."""
    calls: list = []
    _patch_phone(monkeypatch, calls)

    with get_db_session() as session:
        _cleanup(session)
        listing = _make_listing(
            session,
            "901",
            status=ListingStatus.PUBLISHED.value,
            external_url="https://www.aukro.cz/inzerat/123",
            publish_evidence={"marketplace_feedback": {"verified": True}},
        )
        job = create_job(
            session,
            "PUBLISH_LISTING",
            {"listing_id": listing.id, "item_code": "901", "marketplace_key": "aukro_cz"},
            idempotency_key=f"idem-noop:{listing.id}",
        )
        session.commit()

        assert process_one_job(session) is True

        session.expire_all()
        assert calls == [], "телефон не должен дёргаться при повторном прогоне"
        stored_job = session.get(Job, job.id)
        assert stored_job.state == "DONE"
        stored_listing = session.get(Listing, listing.id)
        skipped = (stored_listing.publish_evidence or {}).get("publish_skipped")
        assert skipped and skipped["reason"], "причина пропуска должна быть записана"
        assert stored_listing.status == ListingStatus.PUBLISHED.value
        _cleanup(session)


def test_publish_job_skipped_when_listing_already_publishing(monkeypatch):
    """Status-only guard: PUBLISHING without url/evidence also skips the phone."""
    calls: list = []
    _patch_phone(monkeypatch, calls)

    with get_db_session() as session:
        _cleanup(session)
        listing = _make_listing(session, "902", status=ListingStatus.PUBLISHING.value)
        job = create_job(
            session,
            "PUBLISH_LISTING",
            {"listing_id": listing.id, "item_code": "902", "marketplace_key": "aukro_cz"},
            idempotency_key=f"idem-publishing:{listing.id}",
        )
        session.commit()

        assert process_one_job(session) is True

        session.expire_all()
        assert calls == []
        stored_job = session.get(Job, job.id)
        assert stored_job.state == "DONE"
        stored_listing = session.get(Listing, listing.id)
        skipped = (stored_listing.publish_evidence or {}).get("publish_skipped")
        assert skipped and skipped["reason"]
        _cleanup(session)


def test_guard_detects_pending_publish_job():
    """has_duplicate_active_listing_or_job must see PENDING jobs, not only QUEUED/RUNNING."""
    from nextlife.services.listings_ops import has_duplicate_active_listing_or_job

    with get_db_session() as session:
        _cleanup(session)
        listing = _make_listing(session, "903", status=ListingStatus.APPROVED.value)
        create_job(
            session,
            "PUBLISH_LISTING",
            {"listing_id": listing.id, "item_code": "903", "marketplace_key": "aukro_cz"},
            idempotency_key=f"guard-pending:{listing.id}",
        )
        session.flush()

        refusal = has_duplicate_active_listing_or_job(session, listing)
        assert refusal and "очереди" in refusal
        _cleanup(session)


def test_create_publish_batch_skips_listing_with_queued_job():
    """create_publish_batch must call the guard: a queued job blocks a new one."""
    with get_db_session() as session:
        _cleanup(session)
        listing = _make_listing(session, "904", status=ListingStatus.APPROVED.value)
        create_job(
            session,
            "PUBLISH_LISTING",
            {"listing_id": listing.id, "item_code": "904", "marketplace_key": "aukro_cz"},
            idempotency_key=f"guard-batch:{listing.id}",
        )
        session.flush()

        batch_id = create_publish_batch(session, [listing.id])
        session.flush()

        batch_jobs = session.scalars(select(Job).where(Job.batch_id == batch_id)).all()
        assert batch_jobs == [], "дубль не должен получать вторую job'у"
        stored = session.get(Listing, listing.id)
        assert stored.status == ListingStatus.APPROVED.value
        assert stored.last_error_text and "очереди" in stored.last_error_text
        _cleanup(session)


def test_create_publish_batch_skips_when_sibling_active():
    """A published sibling on the same marketplace blocks the batch job."""
    with get_db_session() as session:
        _cleanup(session)
        item = Item(
            code="905",
            title="Idem test 905",
            kind="SELL",
            category_key="elektro",
            condition_key="used",
            status="READY_FOR_SALE",
        )
        session.add(item)
        session.flush()
        session.add(
            Listing(
                item_code="905",
                marketplace_key="aukro_cz",
                price=Decimal("500"),
                currency="CZK",
                price_base=Decimal("500"),
                title="Активное объявление на площадке",
                status=ListingStatus.PUBLISHED.value,
                external_url="https://www.aukro.cz/inzerat/111",
            )
        )
        second = Listing(
            item_code="905",
            marketplace_key="aukro_cz",
            price=Decimal("500"),
            currency="CZK",
            price_base=Decimal("500"),
            title="Второе объявление того же лота",
            status=ListingStatus.APPROVED.value,
        )
        session.add(second)
        session.flush()

        batch_id = create_publish_batch(session, [second.id])
        session.flush()

        batch_jobs = session.scalars(select(Job).where(Job.batch_id == batch_id)).all()
        assert batch_jobs == []
        stored = session.get(Listing, second.id)
        assert stored.status == ListingStatus.APPROVED.value
        assert stored.last_error_text and "активное" in stored.last_error_text
        _cleanup(session)


def test_batch_summary_counts_done_state():
    """get_batch_summary must count succeeded by DONE (was dead 'SUCCESS')."""
    with get_db_session() as session:
        _cleanup(session)
        listing = _make_listing(session, "906", status=ListingStatus.APPROVED.value)
        batch_id = create_publish_batch(session, [listing.id])
        session.flush()

        jobs = session.scalars(select(Job).where(Job.batch_id == batch_id)).all()
        assert len(jobs) == 1
        jobs[0].state = "DONE"
        session.flush()

        summary = get_batch_summary(session, batch_id)
        assert summary["total"] == 1
        assert summary["succeeded"] == 1
        assert summary["failed"] == 0
        assert summary["is_completed"] is True
        _cleanup(session)


def test_batch_check_defect_does_not_roll_back_done(monkeypatch):
    """DONE is committed before the batch check; its failure must not undo it."""
    import nextlife.jobs.worker as worker_mod

    def _boom(batch_id: str, session) -> None:
        raise RuntimeError("дефект отчёта батча")

    monkeypatch.setattr(worker_mod, "_check_batch_completion", _boom)

    with get_db_session() as session:
        _cleanup(session)
        listing = _make_listing(
            session,
            "907",
            status=ListingStatus.PUBLISHED.value,
            external_url="https://www.aukro.cz/inzerat/777",
            publish_evidence={"marketplace_feedback": {"verified": True}},
        )
        batch_id = str(uuid.uuid4())
        job = create_job(
            session,
            "PUBLISH_LISTING",
            {"listing_id": listing.id, "item_code": "907", "marketplace_key": "aukro_cz"},
            batch_id=batch_id,
            idempotency_key=f"batch-defect:{listing.id}",
        )
        session.commit()

        assert process_one_job(session) is True

        session.expire_all()
        stored_job = session.get(Job, job.id)
        assert stored_job.state == "DONE", "дефект batch-check не откатывает публикацию"
        _cleanup(session)


def test_check_batch_completion_counts_from_job_table(caplog):
    """_check_batch_completion counts the batch from the job table (no BatchJob)."""
    import nextlife.jobs.worker as worker_mod

    with get_db_session() as session:
        _cleanup(session)
        _make_listing(session, "908", status=ListingStatus.PUBLISHED.value)
        batch_id = str(uuid.uuid4())
        for suffix in ("a", "b"):
            create_job(
                session,
                "PUBLISH_LISTING",
                {"listing_id": "idem", "item_code": "908", "marketplace_key": "aukro_cz"},
                batch_id=batch_id,
                idempotency_key=f"batch-count:{suffix}:{batch_id}",
            )
        jobs = session.scalars(select(Job).where(Job.batch_id == batch_id)).all()
        for j in jobs:
            j.state = "DONE"
        session.flush()

        with caplog.at_level(logging.INFO, logger="nextlife.worker"):
            worker_mod._check_batch_completion(batch_id, session)
        assert "Всего: 2, успешно: 2, ошибок: 0" in caplog.text

        # Incomplete batch: no completion log.
        jobs = session.scalars(select(Job).where(Job.batch_id == batch_id)).all()
        jobs[0].state = "PENDING"
        session.flush()
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="nextlife.worker"):
            worker_mod._check_batch_completion(batch_id, session)
        assert "completed" not in caplog.text
        _cleanup(session)
