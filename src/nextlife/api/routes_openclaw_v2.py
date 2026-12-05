"""OpenClaw API gateway v2 (TZ §12).

Endpoints:
- Stock: price-research (GET/POST), ready (POST), listings/prepare (POST)
- Listings: list (GET), get/patch (GET/PATCH), approve/unapprove (POST),
  publish-approved (POST), unpublish/relist (POST)
- Jobs: get batch job status (GET)
- Messages: list (GET), suggest (POST), send (POST)
- Buy: search (POST), results (GET), kits/analyze (POST)

Rule K-1: Module must strictly be <= 400 lines.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import desc, select

from nextlife.api.routes_openclaw import check_openclaw_auth
from nextlife.core.status import ItemStatus, ListingStatus
from nextlife.jobs.manager import create_job
from nextlife.services.buy import analyze_kit, create_buy_search
from nextlife.services.hidden_listings import present_candidates
from nextlife.services.listings import (
    approve_listing,
    publish_approved_listings,
    relist_listing_now,
    unapprove_listing,
    unpublish_listing,
)
from nextlife.services.messages import list_threads, send_reply, suggest_reply
from nextlife.storage.db import get_db_session
from nextlife.storage.models import BuyCandidate, BuyRequest, Item, ItemPhoto, Job, Listing, Lot

oc_v2_router = APIRouter(prefix="/api/oc", tags=["openclaw-v2"])
_AUTH = Depends(check_openclaw_auth)


class PatchListingPayload(BaseModel):
    title: str | None = None
    description: str | None = None
    price: float | None = None
    category: str | None = None


class SendMessagePayload(BaseModel):
    text: str


class BuySearchPayload(BaseModel):
    query: str
    currency: str = "CZK"
    max_price: float | None = None
    budget: float | None = None


# --- STOCK ENDPOINTS ---
@oc_v2_router.post("/stock/{code}/price-research")
def oc_post_price_research(code: str, auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        item = session.get(Item, code)
        if not item:
            raise HTTPException(status_code=404, detail="Item not found")
        job = create_job(session, kind="PRICE_RESEARCH", payload={"item_code": code})
        session.commit()
        return {"job_id": job.id, "status": "queued"}


@oc_v2_router.get("/stock/{code}/price-research")
def oc_get_price_research(code: str, auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        item = session.get(Item, code)
        if not item:
            raise HTTPException(status_code=404, detail="Item not found")
        return {
            "item_code": item.code,
            "target_price": float(item.target_price) if item.target_price is not None else None,
            "currency": item.target_currency or "CZK",
            "status": item.status,
            "notes": (item.attrs or {}).get("research_notes"),
        }


@oc_v2_router.post("/stock/{code}/ready")
def oc_post_stock_ready(code: str, auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        item = session.get(Item, code)
        if not item:
            raise HTTPException(status_code=404, detail="Item not found")
        photos = session.scalars(select(ItemPhoto).where(ItemPhoto.item_code == code)).all()
        unmet = []
        if len(photos) == 0:
            unmet.append("Нет фотографий")
        if not item.target_price or item.target_price <= 0:
            unmet.append("Не задана цена")
        if not item.title or not item.title.strip():
            unmet.append("Не заполнено название")
        if not item.description or not item.description.strip():
            unmet.append("Не заполнено описание")
        lot = session.scalar(select(Lot).where(Lot.code == code))
        shipping_policy = (lot.shipping_policy if lot else None) or getattr(item, "shipping_policy", None)
        if not shipping_policy:
            unmet.append("Не выбрана доставка")

        if unmet:
            raise HTTPException(status_code=409, detail={"error": "Checklist not met", "unmet": unmet})

        item.status = ItemStatus.READY_FOR_SALE.value
        session.commit()
        return {"ok": True, "status": item.status, "code": item.code}


@oc_v2_router.post("/stock/{code}/listings/prepare")
def oc_post_listings_prepare(code: str, auth: bool = _AUTH) -> dict[str, Any]:
    from nextlife.services.listings import prepare_item_listings
    with get_db_session() as session:
        item = session.get(Item, code)
        if not item:
            raise HTTPException(status_code=404, detail="Item not found")
        created = prepare_item_listings(session, item_code=code)
        session.commit()
        return {"ok": True, "created": len(created)}


# --- LISTINGS ENDPOINTS ---
@oc_v2_router.get("/listings")
def oc_get_listings(
    status_filter: str | None = Query(default=None, alias="status"),
    marketplace: str | None = Query(default=None),
    sort: str = Query(default="newest"),
    auth: bool = _AUTH,
) -> list[dict[str, Any]]:
    with get_db_session() as session:
        stmt = select(Listing)
        if status_filter:
            stmt = stmt.where(Listing.status == status_filter)
        if marketplace:
            stmt = stmt.where(Listing.marketplace_key == marketplace)
        stmt = stmt.order_by(desc(Listing.created_at))
        listings = session.scalars(stmt).all()
        return [
            {
                "id": lst.id,
                "item_code": lst.item_code,
                "marketplace": lst.marketplace_key,
                "title": lst.title,
                "price": float(lst.price) if lst.price is not None else None,
                "currency": lst.currency,
                "status": lst.status,
                "url": lst.publish_evidence.get("url") if lst.publish_evidence else None,
            }
            for lst in listings
        ]


@oc_v2_router.get("/listings/{listing_id}")
def oc_get_listing(listing_id: int, auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        lst = session.get(Listing, listing_id)
        if not lst:
            raise HTTPException(status_code=404, detail="Listing not found")
        return {
            "id": lst.id,
            "item_code": lst.item_code,
            "marketplace": lst.marketplace_key,
            "title": lst.title,
            "description": lst.description,
            "price": float(lst.price) if lst.price is not None else None,
            "currency": lst.currency,
            "status": lst.status,
            "category": lst.category_raw,
            "publish_evidence": lst.publish_evidence,
        }


@oc_v2_router.patch("/listings/{listing_id}")
def oc_patch_listing(listing_id: int, payload: PatchListingPayload, auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        lst = session.get(Listing, listing_id)
        if not lst:
            raise HTTPException(status_code=404, detail="Listing not found")
        if payload.title is not None:
            lst.title = payload.title
        if payload.description is not None:
            lst.description = payload.description
        if payload.price is not None:
            lst.price = Decimal(str(payload.price))
        if payload.category is not None:
            lst.category_raw = payload.category
        session.commit()
        return {"ok": True, "id": lst.id, "status": lst.status}


@oc_v2_router.post("/listings/{listing_id}/approve")
def oc_approve_listing(listing_id: int, auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        approve_listing(session, listing_id)
        session.commit()
        return {"ok": True, "status": ListingStatus.APPROVED.value}


@oc_v2_router.post("/listings/{listing_id}/unapprove")
def oc_unapprove_listing(listing_id: int, auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        unapprove_listing(session, listing_id)
        session.commit()
        return {"ok": True, "status": ListingStatus.DRAFT.value}


@oc_v2_router.post("/listings/publish-approved")
def oc_publish_approved(auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        res = publish_approved_listings(session)
        session.commit()
        return res


@oc_v2_router.get("/jobs/{batch_id}")
def oc_get_batch_job(batch_id: str, auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        job = session.get(Job, batch_id)
        if not job:
            stmt = select(Job).where(Job.payload.op("->>")("batch_id") == batch_id)
            job = session.scalars(stmt).first()
        if not job:
            raise HTTPException(status_code=404, detail="Job/Batch not found")
        return {
            "id": job.id,
            "kind": job.kind,
            "state": job.state,
            "payload": job.payload,
            "result": job.result,
            "error": job.error,
        }


@oc_v2_router.post("/listings/{listing_id}/unpublish")
def oc_unpublish_listing(listing_id: int, auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        res = unpublish_listing(session, listing_id)
        session.commit()
        return res


@oc_v2_router.post("/listings/{listing_id}/relist")
def oc_relist_listing(listing_id: int, auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        res = relist_listing_now(session, listing_id)
        session.commit()
        return res


# --- MESSAGES ENDPOINTS ---
@oc_v2_router.get("/messages/threads")
@oc_v2_router.get("/messages")
def oc_get_messages(unread: bool = False, auth: bool = _AUTH) -> list[dict[str, Any]]:
    with get_db_session() as session:
        return list_threads(session, filter_group="unread" if unread else "all")


@oc_v2_router.post("/messages/{thread_id}/suggest")
def oc_suggest_message(thread_id: int, auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        suggestion = suggest_reply(session, thread_id)
        return {"suggestion": suggestion}


@oc_v2_router.post("/messages/{thread_id}/send")
def oc_send_message(thread_id: int, payload: SendMessagePayload, auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        msg = send_reply(session, thread_id=thread_id, reply_ru=payload.text)
        session.commit()
        return {"ok": True, "message_id": msg.id}


# --- BUY ENDPOINTS ---
@oc_v2_router.post("/buy/search")
def oc_buy_search(payload: BuySearchPayload, auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        price_val = payload.max_price if payload.max_price is not None else payload.budget
        max_price_dec = Decimal(str(price_val)) if price_val is not None else None
        res = create_buy_search(
            session=session,
            query=payload.query,
            currency=payload.currency,
            max_price=max_price_dec,
            budget=max_price_dec,
        )
        if isinstance(res, tuple):
            req, job = res
            job_id = getattr(job, "id", str(uuid.uuid4()))
        else:
            req = res
            job_id = str(uuid.uuid4())
        raw = list(
            session.scalars(select(BuyCandidate).where(BuyCandidate.request_id == req.id)).all()
        )
        formatted = present_candidates(session, raw)
        session.commit()
        return {
            "ok": True,
            "request_id": req.id,
            "job_id": job_id,
            "count": len(formatted),
            "candidates": formatted,
        }


def _fetch_buy_results(
    session: Session,
    request_id: str | None,
    condition: str,
    offer_type: str,
    sort: str,
) -> dict[str, Any]:
    current_req = None
    if request_id is not None:
        current_req = session.get(BuyRequest, request_id)
        if not current_req:
            raise HTTPException(status_code=404, detail=f"Buy request not found: {request_id}")
    else:
        current_req = session.scalars(
            select(BuyRequest).order_by(desc(BuyRequest.created_at)).limit(1)
        ).first()

    candidates_raw: list[BuyCandidate] = []
    if current_req:
        candidates_raw = list(
            session.scalars(
                select(BuyCandidate).where(BuyCandidate.request_id == current_req.id)
            ).all()
        )
    else:
        candidates_raw = list(
            session.scalars(
                select(BuyCandidate).order_by(desc(BuyCandidate.created_at)).limit(50)
            ).all()
        )

    formatted = present_candidates(
        session,
        candidates_raw,
        condition_filter=condition,
        type_filter=offer_type,
        sort=sort,
    )
    return {
        "request_id": current_req.id if current_req else None,
        "query": current_req.query if current_req else None,
        "currency": current_req.currency if current_req else None,
        "created_at": current_req.created_at.isoformat() if current_req and current_req.created_at else None,
        "count": len(formatted),
        "candidates": formatted,
    }


@oc_v2_router.get("/buy/results")
def oc_get_buy_results(
    condition: str = "all",
    offer_type: str = "all",
    sort: str = "total_asc",
    auth: bool = _AUTH,
) -> dict[str, Any]:
    with get_db_session() as session:
        return _fetch_buy_results(session, None, condition, offer_type, sort)


@oc_v2_router.get("/buy/results/{request_id}")
@oc_v2_router.get("/buy/{request_id}")
def oc_get_buy_results_by_id(
    request_id: str,
    condition: str = "all",
    offer_type: str = "all",
    sort: str = "total_asc",
    auth: bool = _AUTH,
) -> dict[str, Any]:
    with get_db_session() as session:
        return _fetch_buy_results(session, request_id, condition, offer_type, sort)


@oc_v2_router.post("/buy/{request_id}/kits/analyze")
def oc_analyze_kits(request_id: str, auth: bool = _AUTH) -> dict[str, Any]:
    from nextlife.services.buy import _parse_verdict
    with get_db_session() as session:
        candidates = session.scalars(select(BuyCandidate).where(BuyCandidate.request_id == request_id)).all()
        kits = [c for c in candidates if _parse_verdict(c.verdict).get("is_kit")]
        results = []
        for k in kits:
            res = analyze_kit(session, k.id)
            results.append({"candidate_id": k.id, "analysis": res})
        session.commit()
        return {"ok": True, "analyzed_count": len(results), "results": results}
