"""OpenClaw endpoints for hiding buy-search listings.

Registered before the ``/buy/{request_id}`` route so ``/buy/hidden`` is not
captured as a request id.

Rule K-1: Module must strictly be <= 400 lines.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel

from nextlife.api.routes_openclaw import check_openclaw_auth
from nextlife.services.hidden_listings import (
    HiddenListingError,
    hide_candidate,
    hide_url,
    list_hidden,
    restore_hidden,
    serialize_hidden,
)
from nextlife.storage.db import get_db_session

oc_hide_router = APIRouter(prefix="/api/oc", tags=["openclaw-hide"])
_AUTH = Depends(check_openclaw_auth)


class HideCandidatePayload(BaseModel):
    reason: str | None = None


class HideUrlPayload(BaseModel):
    marketplace_key: str
    external_url: str
    title: str | None = None
    reason: str | None = None


def _http(exc: HiddenListingError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


@oc_hide_router.post("/buy/candidates/{candidate_id}/hide")
def oc_hide_candidate(
    candidate_id: str,
    payload: HideCandidatePayload | None = Body(default=None),
    auth: bool = _AUTH,
) -> dict[str, Any]:
    reason = payload.reason if payload is not None else None
    with get_db_session() as session:
        try:
            row, already = hide_candidate(session, candidate_id, reason=reason)
        except HiddenListingError as exc:
            raise _http(exc) from exc
        body = serialize_hidden(row)
        body["ok"] = True
        body["already_hidden"] = already
        return body


@oc_hide_router.post("/buy/hide")
def oc_hide_url(payload: HideUrlPayload, auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        try:
            row, already = hide_url(
                session,
                marketplace_key=payload.marketplace_key,
                external_url=payload.external_url,
                title=payload.title,
                reason=payload.reason,
            )
        except HiddenListingError as exc:
            raise _http(exc) from exc
        body = serialize_hidden(row)
        body["ok"] = True
        body["already_hidden"] = already
        return body


@oc_hide_router.get("/buy/hidden")
def oc_list_hidden(auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        rows = list_hidden(session)
        return {"count": len(rows), "hidden": [serialize_hidden(row) for row in rows]}


@oc_hide_router.delete("/buy/hidden/{hidden_id}")
def oc_restore_hidden(hidden_id: str, auth: bool = _AUTH) -> dict[str, Any]:
    with get_db_session() as session:
        try:
            restore_hidden(session, hidden_id)
        except HiddenListingError as exc:
            raise _http(exc) from exc
        return {"ok": True, "id": hidden_id}
