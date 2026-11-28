"""PO endpoints. Thin: parse input -> call services (which call authz) -> serialize.

Every route depends on `current_user` (401 if not logged in). Every other
permission decision is made inside services.py by calling authz.py.
"""
from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import case, select
from sqlalchemy.orm import Session

from .. import authz, services
from ..config import Settings, get_settings
from ..db import get_db
from ..errors import AppError
from ..models import PurchaseOrder, Status, User
from ..schemas import POIn, POUpdate, RejectIn, VersionIn, to_draft
from ..security import current_user
from ..serializers import po_detail, po_summary
from ..storage import LocalStorage, StorageError, get_storage

router = APIRouter(prefix="/api", tags=["purchase orders"])


def _read_upload(file: UploadFile, settings: Settings) -> bytes:
    data = file.file.read(settings.max_upload_bytes + 1)
    if len(data) > settings.max_upload_bytes:
        raise AppError(413, "file_too_large", f"The file is larger than {settings.max_upload_mb} MB.")
    return data


@router.get("/pos")
def list_pos(
    view: Literal["all", "mine", "queue"] = "all",
    status: str | None = Query(None, pattern="^(DRAFT|SUBMITTED|APPROVED|REJECTED)$"),
    limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0),
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    q = authz.visible_pos(user)
    if view == "mine":
        q = q.where(PurchaseOrder.created_by == user.id)
    elif view == "queue":  # what this approver can act on right now, oldest first
        authz.require_approver(user)
        q = q.where(PurchaseOrder.status == Status.SUBMITTED, PurchaseOrder.created_by != user.id)
    if status:
        q = q.where(PurchaseOrder.status == status)
    order = [PurchaseOrder.submitted_at.asc()] if view == "queue" else [
        case((PurchaseOrder.status == Status.SUBMITTED, 0), else_=1), PurchaseOrder.updated_at.desc()]
    rows = db.execute(q.order_by(*order).limit(limit).offset(offset)).unique().scalars().all()
    return {"items": [po_summary(p, user) for p in rows], "counts": services.count_by_status(db, user)}


@router.post("/pos/upload", status_code=201)
def upload_po(file: UploadFile = File(...), user: User = Depends(current_user), db: Session = Depends(get_db),
              settings: Settings = Depends(get_settings)):
    data = _read_upload(file, settings)
    po = services.create_from_upload(db, get_storage(settings), settings, user, file.filename, data)
    return po_detail(db, po, user)


@router.post("/pos", status_code=201)
def create_po(body: POIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    authz.require_creator(user)
    draft, issues = to_draft(body)
    if issues:
        raise AppError(422, "invalid_fields", "Some values couldn't be read.", issues=[i.__dict__ for i in issues])
    po = services.create_manual(db, user, draft)
    return po_detail(db, po, user)


@router.get("/pos/{po_id}")
def get_po(po_id: uuid.UUID, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return po_detail(db, authz.get_visible_po(db, user, po_id), user)


@router.put("/pos/{po_id}")
def update_po(po_id: uuid.UUID, body: POUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    draft, issues = to_draft(body)
    if issues:
        raise AppError(422, "invalid_fields", "Some values couldn't be read.", issues=[i.__dict__ for i in issues])
    po = services.update_po(db, user, po_id, draft, body.version)
    return po_detail(db, po, user)


@router.post("/pos/{po_id}/submit")
def submit_po(po_id: uuid.UUID, body: VersionIn | None = None, user: User = Depends(current_user),
              db: Session = Depends(get_db)):
    po = services.submit_po(db, user, po_id, body.version if body else None)
    return po_detail(db, po, user)


@router.post("/pos/{po_id}/approve")
def approve_po(po_id: uuid.UUID, body: VersionIn | None = None, user: User = Depends(current_user),
               db: Session = Depends(get_db)):
    po = services.decide_po(db, user, po_id, approve=True, version=body.version if body else None)
    return po_detail(db, po, user)


@router.post("/pos/{po_id}/reject")
def reject_po(po_id: uuid.UUID, body: RejectIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    po = services.decide_po(db, user, po_id, approve=False, version=body.version, reason=body.reason)
    return po_detail(db, po, user)


def _signed_document_url(db: Session, user: User, po_id: uuid.UUID, settings: Settings) -> str:
    po = authz.get_visible_po(db, user, po_id)  # same rule as the PO page: no PO access, no PDF
    doc = po.current_document
    if doc is None:
        raise AppError(404, "no_document", "This PO has no PDF attached.")
    try:
        return get_storage(settings).signed_url(doc.storage_key, settings.signed_url_ttl_seconds)
    except StorageError as e:
        raise AppError(503, "storage_unavailable", "The PDF can't be opened right now. Please try again.") from e


@router.get("/pos/{po_id}/document/link")
def document_link(po_id: uuid.UUID, user: User = Depends(current_user), db: Session = Depends(get_db),
                  settings: Settings = Depends(get_settings)):
    """What the web page uses: an iframe can't send the Bearer header, so the page asks for a
    signed link (authorized here) and points the iframe at it. The link expires in 60 s."""
    url = _signed_document_url(db, user, po_id, settings)
    return JSONResponse({"url": url, "expires_in": settings.signed_url_ttl_seconds},
                        headers={"Cache-Control": "no-store"})


@router.get("/pos/{po_id}/document")
def get_document(po_id: uuid.UUID, user: User = Depends(current_user), db: Session = Depends(get_db),
                 settings: Settings = Depends(get_settings)):
    """For API clients: authorize, then redirect to the signed link (`curl -L` follows it)."""
    url = _signed_document_url(db, user, po_id, settings)
    return RedirectResponse(url, status_code=307, headers={"Cache-Control": "no-store"})


@router.get("/files/{key:path}", include_in_schema=False)
def local_file(key: str, exp: int, sig: str, settings: Settings = Depends(get_settings)):
    """Local-disk backend only: serves the signed links LocalStorage mints (Supabase serves its own)."""
    storage = get_storage(settings)
    if not isinstance(storage, LocalStorage):
        raise AppError(404, "not_found", "Not found.")
    try:
        data = storage.read_signed(key, exp, sig)
    except StorageError as e:
        raise AppError(404, "link_expired", "This PDF link has expired. Open the PO again.") from e
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": "inline", "Cache-Control": "private, no-store"})


@router.post("/pos/{po_id}/document", status_code=201)
def attach_document(po_id: uuid.UUID, file: UploadFile = File(...), user: User = Depends(current_user),
                    db: Session = Depends(get_db), settings: Settings = Depends(get_settings)):
    data = _read_upload(file, settings)
    po = services.attach_document(db, get_storage(settings), settings, user, po_id, file.filename, data)
    return po_detail(db, po, user)


class ValidateIn(POIn):
    po_id: uuid.UUID | None = None


@router.post("/validate")
def validate(body: ValidateIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Live checks while the creator types. The browser never decides validity - it asks.
    Read-only, so it's the same code path as submit without the state change."""
    authz.require_creator(user)
    po = authz.get_visible_po(db, user, body.po_id) if body.po_id else None
    draft, parse_issues = to_draft(body)
    report = services.check_draft(db, draft, po)
    out = report.as_dict()
    out["issues"] = [i.__dict__ for i in parse_issues] + out["issues"]
    out["ok_to_submit"] = out["ok_to_submit"] and not parse_issues
    return out


@router.get("/pos/{po_id}/history")
def history(po_id: uuid.UUID, user: User = Depends(current_user), db: Session = Depends(get_db)):
    po = authz.get_visible_po(db, user, po_id)
    from ..serializers import event_dict
    return {"items": [event_dict(e) for e in po.events]}


@router.get("/stats")
def stats(user: User = Depends(current_user), db: Session = Depends(get_db)):
    counts = services.count_by_status(db, user)
    waiting = 0
    if user.is_approver:
        waiting = len(db.execute(select(PurchaseOrder.id).where(
            PurchaseOrder.status == Status.SUBMITTED, PurchaseOrder.created_by != user.id)).all())
    return {"counts": counts, "awaiting_my_decision": waiting}
