"""Job execution handlers for NextLife worker."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from nextlife.core.status import ItemStatus, ListingStatus
from nextlife.storage.models import Item, Listing

logger = logging.getLogger("nextlife.worker.handlers")

# Фаза 2 §2.2 — подтверждение живого объявления после модерации площадки.
# Aukro держит свежее объявление на модерации ~3.5 ч (prod fbc450cd 10:58),
# поэтому живость подтверждается цепочкой запланированных job'ов: опрос раз
# в MODERATION_POLL_INTERVAL_S до потолка MODERATION_MAX_ATTEMPTS.
MODERATION_POLL_INTERVAL_S = 900
MODERATION_MAX_ATTEMPTS = 16


def _publish_failure(res: dict[str, Any], fallback: str) -> tuple[str, str]:
    """User-facing cause, the steps already taken, and the remedy sentence."""
    errors = [str(item) for item in (res.get("errors") or [fallback])]
    steps = [str(item) for item in (res.get("steps") or [])]
    text = "; ".join(errors)
    if steps:
        text = f"{text} Что сделано: {' → '.join(steps[-8:])}"
    hint = "Объявление не отправлено. Исправьте причину выше и повторите публикацию."
    for item in errors:
        if "Устранение:" in item:
            hint = item.split("Устранение:", 1)[1].strip()
    return text[:4000], hint[:1000]


def _apply_marketplace_feedback(listing: Listing, feedback: dict[str, Any]) -> None:
    """Sync factual parameters with live marketplace feedback and record evidence."""
    if feedback.get("price") is not None:
        if not listing.price_base:
            listing.price_base = listing.price
        listing.price = Decimal(str(feedback["price"]))
    if feedback.get("currency"):
        listing.currency = feedback["currency"]
    if feedback.get("expires_at"):
        listing.expires_at = feedback["expires_at"]
    evidence = dict(listing.publish_evidence or {})
    evidence["marketplace_feedback"] = {
        "verified": True,
        "verified_at": datetime.now(UTC).isoformat(),
        "price": float(listing.price),
        "currency": listing.currency,
        "expires_at": listing.expires_at.isoformat() if listing.expires_at else None,
        "title": feedback.get("title") or listing.title,
        "url": listing.external_url,
    }
    listing.publish_evidence = evidence


def _confirm_listing_published(listing: Listing, session: Session) -> None:
    """Mark the listing PUBLISHED and propagate the fact to the item."""
    from nextlife.services.marketplace_shipping import get_marketplace_listing_ttl

    now = datetime.now(UTC)
    listing.status = ListingStatus.PUBLISHED.value
    listing.published_at = now
    if not listing.first_published_at:
        listing.first_published_at = now
    if not listing.expires_at:
        listing.expires_at = now + timedelta(days=get_marketplace_listing_ttl(listing.marketplace_key))
    listing.last_error_text = None
    listing.last_error_hint = None
    item = session.get(Item, listing.item_code)
    if item and item.status not in (ItemStatus.SOLD.value, ItemStatus.RESERVED.value, ItemStatus.DELETED.value):
        item.status = ItemStatus.PUBLISHED.value


def _schedule_moderation_poll(session: Session, listing: Listing, attempt: int) -> None:
    """Queue the next VERIFY_LISTING_LIVE poll MODERATION_POLL_INTERVAL_S out."""
    from nextlife.jobs.manager import create_job

    create_job(
        session,
        "VERIFY_LISTING_LIVE",
        {
            "listing_id": listing.id,
            "item_code": listing.item_code,
            "marketplace_key": listing.marketplace_key,
            "attempt": attempt,
        },
        idempotency_key=f"moderation-poll:{listing.id}:{attempt}",
        run_after=datetime.now(UTC) + timedelta(seconds=MODERATION_POLL_INTERVAL_S),
    )


def handle_publish_listing(payload: dict[str, Any], session: Session) -> None:
    """Execute PUBLISH_LISTING job with closed-loop verification."""
    listing_id = payload.get("listing_id")
    listing = session.get(Listing, listing_id)
    if not listing:
        raise ValueError(f"Listing {listing_id} not found")

    # Idempotency: an offer that already reached the marketplace must not
    # make the phone publish it a second time. Record why the phone was
    # skipped and finish the job as a no-op.
    skip_reason = None
    if listing.external_url:
        skip_reason = "Объявление уже привязано к ссылке на площадке — телефон не вызывался повторно."
    elif listing.publish_evidence:
        skip_reason = "У объявления уже есть подтверждение публикации — телефон не вызывался повторно."
    elif listing.status in (ListingStatus.PUBLISHED.value, ListingStatus.PUBLISHING.value):
        skip_reason = f"Объявление уже в статусе {listing.status} — телефон не вызывался повторно."
    if skip_reason:
        evidence = dict(listing.publish_evidence or {})
        evidence["publish_skipped"] = {"reason": skip_reason, "at": datetime.now(UTC).isoformat()}
        listing.publish_evidence = evidence
        logger.info(f"Publish skipped for listing {listing.id}: {skip_reason}")
        session.flush()
        return

    listing.status = ListingStatus.PUBLISHING.value
    session.flush()

    from nextlife.connectors.registry import get_connector
    from nextlife.core.config import load_config
    from nextlife.services.listings_reconcile import fetch_marketplace_listing_feedback

    cfg = load_config()
    conn = get_connector(listing.marketplace_key, cfg)
    mp_cfg = cfg.marketplaces.get(listing.marketplace_key)
    can_publish = mp_cfg and (mp_cfg.capabilities.get("publish") or mp_cfg.capabilities.get("post"))

    if not can_publish:
        from nextlife.connectors.base import CapabilityNotSupported
        from nextlife.services.category_gate import publish_blocked_message
        title = getattr(mp_cfg, "title", None) or listing.marketplace_key
        text, hint = publish_blocked_message(
            listing.marketplace_key, str(title), mp_cfg.capabilities if mp_cfg else {}
        )
        listing.status = ListingStatus.FAILED.value
        listing.last_error_text = text
        listing.last_error_hint = hint
        session.flush()
        raise CapabilityNotSupported(text)

    if listing.marketplace_key in ("bazos_cz", "bazos_sk"):
        from nextlife.services.bazos_android_publish import bazos_android_publish_listing
        res = bazos_android_publish_listing(
            title=listing.title or "",
            description=listing.description or "",
            price=str(listing.price or 0),
            category=listing.category_key or "",
            platform=listing.marketplace_key,
            dry_run=False,
            item_code=listing.item_code or "",
        )
        if not res.get("ok"):
            text, hint = _publish_failure(res, "Bazoš не опубликовал объявление")
            listing.status = ListingStatus.FAILED.value
            listing.last_error_text = text
            listing.last_error_hint = hint
            session.flush()
            raise RuntimeError(text)
        url = res.get("external_url") or res.get("final_url")
        if url:
            listing.external_url = url
        if res.get("external_id"):
            listing.external_id = res["external_id"]
    elif listing.marketplace_key == "sbazar_cz":
        from nextlife.services.sbazar_android_publish import sbazar_android_publish_listing
        res = sbazar_android_publish_listing(
            title=listing.title or "",
            description=listing.description or "",
            price=str(listing.price or 0),
            category=listing.category_path or listing.category_key or "Grafické karty",
            dry_run=False,
            item_code=listing.item_code or "",
        )
        if not res.get("ok"):
            text, hint = _publish_failure(res, "SBazar не опубликовал объявление")
            listing.status = ListingStatus.FAILED.value
            listing.last_error_text = text
            listing.last_error_hint = hint
            session.flush()
            raise RuntimeError(text)
        if res.get("final_url"):
            listing.external_url = res["final_url"]
        if res.get("external_id"):
            listing.external_id = res["external_id"]
    elif listing.marketplace_key == "aukro_cz":
        from nextlife.services.aukro_android_publish import aukro_android_publish_listing
        res = aukro_android_publish_listing(
            title=listing.title or "",
            description=listing.description or "",
            price=str(listing.price_base or listing.price or 0),
            category=listing.category_path or listing.category_key or "",
            dry_run=False,
            item_code=listing.item_code or "",
        )
        if res.get("on_moderation"):
            # Aukro принял объявление и поставил его на модерацию: живого URL
            # ещё нет. Подтверждение живости вершит цепочка re-poll job'ов
            # (фаза 2 §2.2), а не этот handler.
            listing.status = ListingStatus.ON_MODERATION.value
            if res.get("external_id"):
                listing.external_id = res["external_id"]
            listing.last_error_text = None
            listing.last_error_hint = None
            session.flush()
            _schedule_moderation_poll(session, listing, attempt=1)
            return
        if not res.get("ok"):
            text, hint = _publish_failure(res, "Aukro не опубликовало объявление")
            listing.status = ListingStatus.FAILED.value
            listing.last_error_text = text
            listing.last_error_hint = hint
            session.flush()
            raise RuntimeError(text)
        if res.get("final_url"):
            listing.external_url = res["final_url"]
        if res.get("external_id"):
            listing.external_id = res["external_id"]
    elif listing.marketplace_key == "facebook_marketplace":
        from nextlife.services.facebook_android_publish import facebook_android_publish_listing
        item_row = session.get(Item, listing.item_code) if listing.item_code else None
        res = facebook_android_publish_listing(
            title=listing.title or "",
            description=listing.description or "",
            price=str(listing.price or 0),
            category=listing.category_path or listing.category_key or "Electronics & Computers",
            condition_key=getattr(item_row, "condition_key", "used") or "used",
            dry_run=False,
            item_code=listing.item_code or "",
        )
        if not res.get("ok"):
            text, hint = _publish_failure(res, "Facebook Marketplace не опубликовал объявление")
            listing.status = ListingStatus.FAILED.value
            listing.last_error_text = text
            listing.last_error_hint = hint
            session.flush()
            raise RuntimeError(text)
        if res.get("final_url"):
            listing.external_url = res["final_url"]
        if res.get("external_id"):
            listing.external_id = res["external_id"]
    elif listing.marketplace_key == "vinted":
        from nextlife.services.vinted_android_publish import vinted_android_publish_listing
        item_row = session.get(Item, listing.item_code) if listing.item_code else None
        res = vinted_android_publish_listing(
            title=listing.title or "",
            description=listing.description or "",
            price=str(listing.price or 0),
            category=listing.category_path or listing.category_key or "Elektronika / Sluchátka a přenosné audio",
            condition_key=getattr(item_row, "condition_key", "used") or "used",
            dry_run=False,
            item_code=listing.item_code or "",
        )
        if not res.get("ok"):
            text, hint = _publish_failure(res, "Vinted не опубликовал объявление")
            listing.status = ListingStatus.FAILED.value
            listing.last_error_text = text
            listing.last_error_hint = hint
            session.flush()
            raise RuntimeError(text)
        if res.get("final_url"):
            listing.external_url = res["final_url"]
        if res.get("external_id"):
            listing.external_id = res["external_id"]
    else:
        if hasattr(conn, "post_listing"):
            res = conn.post_listing(listing)
            if isinstance(res, dict) and res.get("external_url"):
                listing.external_url = res["external_url"]
        elif hasattr(conn, "publish"):
            try:
                pub_res = conn.publish({
                    "title": listing.title or "",
                    "description": listing.description or "",
                    "price": str(listing.price or 0),
                    "category": listing.category_path or listing.category_key or "",
                    "item_code": listing.item_code or "",
                }, dry_run=False)
                if hasattr(pub_res, "external_url") and pub_res.external_url:
                    listing.external_url = pub_res.external_url
                if hasattr(pub_res, "external_id") and pub_res.external_id:
                    listing.external_id = pub_res.external_id
            except Exception as exc:
                listing.status = ListingStatus.FAILED.value
                listing.last_error_text = str(exc)[:4000]
                if "Устранение:" in listing.last_error_text:
                    listing.last_error_hint = listing.last_error_text.split("Устранение:", 1)[1].strip()[:1000]
                else:
                    listing.last_error_hint = "Объявление не отправлено. Исправьте причину в тексте ошибки и повторите."
                session.flush()
                raise
        else:
            listing.status = ListingStatus.FAILED.value
            listing.last_error_text = f"Площадка {listing.marketplace_key} не имеет метода автоматической публикации"
            listing.last_error_hint = "Используйте подготовленный текст и фото для ручного размещения на площадке."
            session.flush()
            raise RuntimeError(listing.last_error_text)

    ext_id = listing.external_id or ""
    ext_url = (listing.external_url or "").rstrip("/")
    if "mock" in ext_id or ext_url.endswith("/create"):
        listing.status = ListingStatus.FAILED.value
        listing.external_id = None
        listing.external_url = None
        listing.last_error_text = (
            "Объявление на площадку не отправлено: коннектор вернул заглушку, а не ссылку на объявление."
        )
        listing.last_error_hint = "Нужна настоящая публикация в коннекторе этой площадки."
        session.flush()
        raise RuntimeError(listing.last_error_text)

    if not listing.external_url:
        listing.status = ListingStatus.FAILED.value
        listing.last_error_text = (
            "Площадка не вернула ссылку на объявление. Оно не отмечено опубликованным."
        )
        listing.last_error_hint = "Повторите публикацию. Если объявление уже есть на сайте, вставьте его ссылку вручную."
        session.flush()
        raise RuntimeError(listing.last_error_text)

    # Closed-loop verification and live feedback extraction (фаза 2 §2.1):
    # PUBLISHED только когда площадка сама вернула живое объявление. TLD-suffix
    # guard раньше пропускал aukro/bazos URL мимо проверки — res.ok оставался
    # единственным основанием для PUBLISHED.
    is_live = False
    import time
    feedback: dict[str, Any] = {}
    for _attempt in range(3):
        feedback = fetch_marketplace_listing_feedback(listing.external_url, listing.marketplace_key)
        if feedback.get("is_live"):
            is_live = True
            break
        time.sleep(2.0)
    if not is_live:
        if feedback.get("moderation"):
            # Страница объявления существует, но площадка ещё не опубликовала
            # её: подтверждение живости уходит в цепочку re-poll job'ов (§2.2).
            listing.status = ListingStatus.ON_MODERATION.value
            listing.last_error_text = None
            listing.last_error_hint = None
            session.flush()
            _schedule_moderation_poll(session, listing, attempt=1)
            return
        listing.status = ListingStatus.FAILED.value
        if feedback.get("error"):
            listing.last_error_text = (
                f"Ссылка {listing.external_url} получена, но проверка её не открыла: {feedback['error']} "
                "Объявление не отмечено опубликованным."
            )
            listing.last_error_hint = "Откройте ссылку. Если объявление на месте, повторно отправлять его не нужно."
        else:
            listing.last_error_text = (
                f"По ссылке {listing.external_url} объявление не найдено. Оно не отмечено опубликованным."
            )
            listing.last_error_hint = "Проверьте, не отклонила ли площадка объявление."
        session.flush()
        raise RuntimeError(listing.last_error_text)

    # Synchronize factual parameters with live marketplace feedback
    _apply_marketplace_feedback(listing, feedback)
    _confirm_listing_published(listing, session)
    session.flush()


def handle_verify_listing_live(payload: dict[str, Any], session: Session) -> None:
    """Confirm a moderated offer became live on the marketplace (фаза 2 §2.2).

    ON_MODERATION → PUBLISHED once the marketplace page is live; otherwise the
    next poll is queued MODERATION_POLL_INTERVAL_S later until
    MODERATION_MAX_ATTEMPTS, then FAILED with the marketplace reason.
    """
    listing_id = payload.get("listing_id")
    listing = session.get(Listing, listing_id)
    if not listing:
        return
    if listing.status not in (ListingStatus.ON_MODERATION.value, ListingStatus.PUBLISHING.value):
        # Already confirmed, failed or removed elsewhere: the poll is stale.
        return
    attempt = int(payload.get("attempt") or 1)

    url = listing.external_url or ""
    if not url and listing.marketplace_key == "aukro_cz":
        # The publish probe searched the index for only 30 s while Aukro
        # moderation lasts ~3.5 h; the re-poll re-searches every cycle.
        from nextlife.services.aukro_android_publish import find_aukro_live_offer_for_listing

        found_url, found_id = find_aukro_live_offer_for_listing(
            listing.title or "",
            str(listing.price_base or listing.price or 0),
            listing.category_path or listing.category_key or "",
        )
        if found_url:
            listing.external_url = found_url
            if found_id and not listing.external_id:
                listing.external_id = found_id
            url = found_url

    from nextlife.services.listings_reconcile import fetch_marketplace_listing_feedback

    feedback: dict[str, Any] = {}
    if url:
        feedback = fetch_marketplace_listing_feedback(url, listing.marketplace_key)

    if url and feedback.get("is_live"):
        _apply_marketplace_feedback(listing, feedback)
        _confirm_listing_published(listing, session)
        session.flush()
        return

    if attempt >= MODERATION_MAX_ATTEMPTS:
        if feedback.get("error"):
            reason = f"проверка не открыла страницу: {feedback['error']}"
        elif feedback.get("moderation"):
            reason = "площадка всё ещё показывает объявление на модерации"
        elif url:
            reason = f"по ссылке {url} объявление не найдено"
        else:
            reason = "объявление так и не появилось в поиске площадки"
        listing.status = ListingStatus.FAILED.value
        listing.last_error_text = (
            f"Площадка не подтвердила живое объявление за {MODERATION_MAX_ATTEMPTS} проверок: {reason}. "
            "Объявление не отмечено опубликованным."
        )
        listing.last_error_hint = "Проверьте объявление на площадке вручную. Если оно там есть, вставьте ссылку вручную."
        session.flush()
        raise RuntimeError(listing.last_error_text)

    evidence = dict(listing.publish_evidence or {})
    evidence["moderation_poll"] = {
        "attempt": attempt,
        "checked_at": datetime.now(UTC).isoformat(),
        "moderation": bool(feedback.get("moderation")),
    }
    listing.publish_evidence = evidence
    session.flush()
    _schedule_moderation_poll(session, listing, attempt + 1)


def handle_unpublish_listing(payload: dict[str, Any], session: Session) -> None:
    """Execute UNPUBLISH_LISTING job with closed-loop verification."""
    listing_id = payload.get("listing_id")
    listing = session.get(Listing, listing_id)
    if not listing:
        return

    from nextlife.services.listings_reconcile import check_url_is_live

    # 1. Attempt unpublishing on the platform
    unpub_err = None
    if listing.marketplace_key in ("bazos_cz", "bazos_sk"):
        from nextlife.services.bazos_android_publish import bazos_android_delete_listing
        try:
            res = bazos_android_delete_listing(
                title=listing.title or "",
                external_id=listing.external_id,
                platform=listing.marketplace_key,
                dry_run=False,
            )
            if not res.get("ok"):
                unpub_err = "; ".join(res.get("errors") or ["Удаление не подтверждено приложением Bazoš"])
        except Exception as exc:
            unpub_err = str(exc)
    else:
        from nextlife.connectors.registry import get_connector
        from nextlife.core.config import load_config
        try:
            cfg = load_config()
            conn = get_connector(listing.marketplace_key, cfg)
            if hasattr(conn, "unpublish"):
                conn.unpublish(listing.external_id or "")
        except Exception as exc:
            unpub_err = str(exc)

    if unpub_err:
        listing.status = ListingStatus.UNPUBLISH_FAILED.value
        listing.last_error_text = f"Ошибка снятия с площадки: {unpub_err}"
        listing.last_error_hint = "Объявление продолжает экспонироваться на площадке! Снимите его вручную."
        session.flush()
        raise RuntimeError(f"Unpublish failed on {listing.marketplace_key}: {unpub_err}")

    # 2. Closed-loop verification: ensure the ad is no longer live on the marketplace
    if listing.external_url and not listing.external_url.rstrip("/").endswith((".cz", ".sk", ".de", ".at", ".com", ".pl")):
        still_live = check_url_is_live(listing.external_url)
        if still_live:
            listing.status = ListingStatus.UNPUBLISH_FAILED.value
            listing.last_error_text = "Проверка показала: объявление всё ещё активно на площадке!"
            listing.last_error_hint = "Снимите объявление вручную по ссылке перехода."
            session.flush()
            raise RuntimeError(f"Listing {listing.id} is still live on {listing.marketplace_key} after unpublish")

    # 3. Confirmed removed
    listing.status = ListingStatus.ARCHIVED.value
    listing.archived_at = datetime.now(UTC)
    listing.last_error_text = None
    listing.last_error_hint = None
    session.flush()

    item = session.get(Item, listing.item_code)
    if item and item.status == ItemStatus.PUBLISHED.value:
        active_cnt = session.scalar(
            select(Listing)
            .where(Listing.item_code == item.code)
            .where(
                Listing.status.in_(
                    [
                        ListingStatus.PUBLISHED.value,
                        ListingStatus.UPDATING.value,
                        ListingStatus.ON_MODERATION.value,
                    ]
                )
            )
        )
        if not active_cnt:
            item.status = ItemStatus.READY_FOR_SALE.value


def handle_relist_listing(payload: dict[str, Any], session: Session) -> None:
    """Execute RELIST_LISTING job with closed-loop verification."""
    old_id = payload.get("listing_id")
    old_listing = session.get(Listing, old_id)
    if not old_listing:
        return

    siblings = session.scalars(
        select(Listing).where(
            Listing.item_code == old_listing.item_code,
            Listing.marketplace_key == old_listing.marketplace_key,
            Listing.id != old_id,
        )
    ).all()
    if isinstance(siblings, (list, tuple)):
        active = {
            ListingStatus.PUBLISHED.value,
            ListingStatus.UPDATING.value,
            ListingStatus.QUEUED.value,
            ListingStatus.ON_MODERATION.value,
        }
        if any(isinstance(s, Listing) and (s.previous_listing_id == old_id or s.status in active) for s in siblings):
            return

    # 1. A live ad is removed first. An ended ad is already off the site:
    #    unpublish would fail (Aukro has no removal API) and block the new offer.
    evidence = dict(old_listing.publish_evidence or {})
    ended = (
        old_listing.status in (ListingStatus.EXPIRED.value, ListingStatus.ARCHIVED.value)
        or bool(evidence.get("relist_approved"))
    )
    if ended:
        evidence.pop("relist_approved", None)
        old_listing.publish_evidence = evidence
        if old_listing.status != ListingStatus.ARCHIVED.value:
            old_listing.status = ListingStatus.EXPIRED.value
        session.flush()
    else:
        handle_unpublish_listing({"listing_id": old_id}, session)

    # 2. Create new listing record in chain
    new_listing = Listing(
        id=str(uuid.uuid4()),
        item_code=old_listing.item_code,
        marketplace_key=old_listing.marketplace_key,
        price=old_listing.price,
        currency=old_listing.currency,
        price_base=old_listing.price_base,
        status=ListingStatus.APPROVED.value,
        title=old_listing.title,
        description=old_listing.description,
        category_path=old_listing.category_path,
        category_key=old_listing.category_key,
        lang=old_listing.lang,
        photo_ids=old_listing.photo_ids,
        category_auto=old_listing.category_auto,
        auto_relist=getattr(old_listing, "auto_relist", False),
        previous_listing_id=old_listing.id,
        first_published_at=old_listing.first_published_at or old_listing.published_at,
    )
    session.add(new_listing)
    session.flush()

    # 3. Publish new listing with verification
    handle_publish_listing({"listing_id": new_listing.id}, session)


def handle_warranty_expire(payload: dict[str, Any], session: Session) -> None:
    """Check and archive sold items with expired warranty (§5.7)."""
    now = datetime.now(UTC).date()
    items = session.scalars(
        select(Item)
        .where(Item.status == ItemStatus.SOLD.value)
        .where(Item.warranty_until.is_not(None))
        .where(Item.warranty_until <= now)
    ).all()
    for it in items:
        it.status = ItemStatus.ARCHIVED.value


def handle_update_listing(payload: dict[str, Any], session: Session) -> None:
    """Execute UPDATE_LISTING job."""
    listing_id = payload.get("listing_id")
    listing = session.get(Listing, listing_id)
    if not listing:
        return

    listing.status = ListingStatus.UPDATING.value
    session.flush()

    listing.status = ListingStatus.PUBLISHED.value
    listing.updated_at = datetime.now(UTC)
    session.flush()
