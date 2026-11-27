"""PO operations: create (upload / manual), edit, submit, approve, reject, attach.

State machine (the only transitions that exist):

    DRAFT ──submit──▶ SUBMITTED ──approve──▶ APPROVED (final)
                          │
                          └──reject(reason)──▶ REJECTED ──edit + resubmit──▶ SUBMITTED

Every transition is ONE conditional UPDATE:
    UPDATE purchase_orders SET status = :to ... WHERE id = :id AND status = :from AND version = :v
If two approvers click at the same instant, both UPDATEs run but only one
matches the WHERE clause; the other gets rowcount 0 and a 409. The history
row is written in the same transaction, so a transition and its audit entry
either both happen or neither does.
"""
from __future__ import annotations

import hashlib
import logging
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import authz
from .checks import CheckReport, LineDraft, PODraft, run_checks
from .config import Settings
from .dates import display as display_date
from .errors import AppError
from .extraction.pipeline import ExtractionResult, UnreadablePdf, extract
from .extraction.sources import OcrBusy
from .models import PODocument, POEvent, POLineItem, PurchaseOrder, Status, User
from .money import to_str
from .storage import Storage, StorageError

log = logging.getLogger("app.po")
audit = logging.getLogger("app.audit")

_SUFFIXES = re.compile(r"\b(pvt|private|ltd|limited|llp|inc|co|company|the|m/s)\b")


def po_number_key(po_number: str | None) -> str | None:
    """PO-2026-001, 'po 2026 001', PO–2026–001 (en dash) -> PO2026001."""
    if not po_number:
        return None
    key = re.sub(r"[^A-Z0-9]", "", po_number.upper())
    return key or None


def vendor_key(name: str | None) -> str | None:
    if not name:
        return None
    key = re.sub(r"[^a-z0-9]", "", _SUFFIXES.sub(" ", name.lower()))
    return key or None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _event(db: Session, po: PurchaseOrder, actor: User, action: str, from_status: str | None,
           to_status: str | None, remark: str | None = None, details: dict | None = None) -> None:
    db.add(POEvent(po_id=po.id, actor_id=actor.id, action=action, from_status=from_status,
                   to_status=to_status, remark=remark, details=details))
    audit.info("po_%s po=%s number=%s by=%s %s->%s", action.lower(), po.id, po.po_number, actor.username,
               from_status, to_status)


# ------------------------------------------------------------- drafts/checks
def draft_of(po: PurchaseOrder) -> PODraft:
    return PODraft(po.po_number, po.po_date, po.vendor_name, po.document_total,
                   [LineDraft(li.sku, li.description, li.quantity, li.unit_price, li.line_total)
                    for li in po.line_items])


def _duplicate_exists(db: Session, number: str | None, exclude_id: uuid.UUID | None) -> bool:
    key = po_number_key(number)
    if not key:
        return False
    q = select(PurchaseOrder.id).where(PurchaseOrder.po_number_key == key)
    if exclude_id:
        q = q.where(PurchaseOrder.id != exclude_id)
    return db.execute(q.limit(1)).first() is not None


def _similar_exists(db: Session, d: PODraft, exclude_id: uuid.UUID | None) -> bool:
    """Same vendor + date + total under a different number: likely the same order sent twice
    (e.g. re-typed number on a forwarded copy). Answers yes/no only - never says whose."""
    vk = vendor_key(d.vendor_name)
    if not (vk and d.po_date and d.document_total is not None):
        return False
    q = select(PurchaseOrder.id).where(PurchaseOrder.vendor_key == vk, PurchaseOrder.po_date == d.po_date,
                                       PurchaseOrder.document_total == d.document_total)
    if exclude_id:
        q = q.where(PurchaseOrder.id != exclude_id)
    key = po_number_key(d.po_number)
    if key:
        q = q.where((PurchaseOrder.po_number_key != key) | PurchaseOrder.po_number_key.is_(None))
    return db.execute(q.limit(1)).first() is not None


def _amount_in_words(po: PurchaseOrder | None) -> Decimal | None:
    doc = po.current_document if po else None
    v = (doc.extraction or {}).get("amount_in_words", {}) if doc else {}
    return Decimal(v["value"]) if v and v.get("value") else None


def check_draft(db: Session, d: PODraft, po: PurchaseOrder | None = None) -> CheckReport:
    exclude = po.id if po else None
    return run_checks(d, duplicate_number=_duplicate_exists(db, d.po_number, exclude),
                      amount_in_words=_amount_in_words(po), similar_po_exists=_similar_exists(db, d, exclude))


# ------------------------------------------------------------ apply/compare
def _apply(po: PurchaseOrder, d: PODraft) -> None:
    po.po_number, po.po_number_key = d.po_number, po_number_key(d.po_number)
    po.po_date = d.po_date
    po.vendor_name, po.vendor_key = d.vendor_name, vendor_key(d.vendor_name)
    po.document_total = d.document_total
    po.line_items.clear()
    for n, li in enumerate(x for x in d.line_items if not x.is_blank()):
        po.line_items.append(POLineItem(position=n, sku=li.sku, description=li.description,
                                        quantity=li.quantity, unit_price=li.unit_price, line_total=li.line_total))


def _fmt(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, Decimal):
        return to_str(v)
    if hasattr(v, "strftime"):
        return display_date(v)
    return str(v)


def diff_drafts(old: PODraft, new: PODraft) -> list[dict]:
    """Field-level changes, used for the EDITED history entry and the 'changed vs PDF' view."""
    out = []
    for f, label in (("po_number", "PO number"), ("po_date", "PO date"), ("vendor_name", "Vendor"),
                     ("document_total", "PO total")):
        a, b = getattr(old, f), getattr(new, f)
        if a != b:
            out.append({"field": f, "label": label, "from": _fmt(a), "to": _fmt(b)})
    old_lines = [li for li in old.line_items if not li.is_blank()]
    new_lines = [li for li in new.line_items if not li.is_blank()]
    for n in range(max(len(old_lines), len(new_lines))):
        a = old_lines[n] if n < len(old_lines) else None
        b = new_lines[n] if n < len(new_lines) else None
        if a is None:
            out.append({"field": f"line_items.{n}", "label": f"Line {n + 1}", "from": None, "to": "added"})
            continue
        if b is None:
            out.append({"field": f"line_items.{n}", "label": f"Line {n + 1}", "from": "present", "to": "removed"})
            continue
        for f, label in (("sku", "SKU"), ("description", "description"), ("quantity", "quantity"),
                         ("unit_price", "unit price"), ("line_total", "line total")):
            x, y = getattr(a, f), getattr(b, f)
            if x != y:
                out.append({"field": f"line_items.{n}.{f}", "label": f"Line {n + 1} {label}",
                            "from": _fmt(x), "to": _fmt(y)})
    return out


def snapshot_draft(extraction: dict) -> PODraft | None:
    """Rebuild what the PDF said from the frozen extraction snapshot."""
    if not extraction or not extraction.get("readable"):
        return None
    from .dates import parse_date
    D = lambda v: Decimal(v) if v not in (None, "") else None  # noqa: E731
    return PODraft(
        extraction.get("po_number"), parse_date(extraction.get("po_date")), extraction.get("vendor_name"),
        D(extraction.get("document_total")),
        [LineDraft(li.get("sku"), li.get("description"), D(li.get("quantity")), D(li.get("unit_price")),
                   D(li.get("line_total"))) for li in extraction.get("line_items", [])])


# ------------------------------------------------------------- extraction
def _validate_pdf_bytes(data: bytes, settings: Settings) -> None:
    if not data:
        raise AppError(400, "empty_file", "The file is empty.")
    if len(data) > settings.max_upload_bytes:
        raise AppError(413, "file_too_large", f"The file is larger than {settings.max_upload_mb} MB.")
    if not data[:1024].lstrip().startswith(b"%PDF-"):
        raise AppError(415, "not_pdf", "Only PDF files can be uploaded.")


def _run_extraction(data: bytes, settings: Settings) -> ExtractionResult:
    try:
        return extract(data, settings)
    except UnreadablePdf as e:
        raise AppError(422, "unreadable_pdf", str(e)) from e
    except OcrBusy as e:
        raise AppError(503, "ocr_busy", str(e), headers={"Retry-After": "10"}) from e


def extraction_snapshot(r: ExtractionResult, d: PODraft | None) -> dict:
    """The brief's JSON shape, plus provenance. Frozen with the document forever."""
    po = r.po
    report = run_checks(d) if d else None
    snap = {
        "readable": r.readable and d is not None,
        "extraction_method": r.method,
        "verdict": r.verdict,
        "message": r.message,
        "po_number": d.po_number if d else None,
        "po_date": d.po_date.isoformat() if d and d.po_date else None,
        "vendor_name": d.vendor_name if d else None,
        "line_items": [{"sku": li.sku, "description": li.description, "quantity": to_str(li.quantity),
                        "unit_price": to_str(li.unit_price), "line_total": to_str(li.line_total)}
                       for li in (d.line_items if d else [])],
        "document_total": to_str(d.document_total) if d else None,
        "calculated_total": to_str(report.calculated_total) if report else None,
        "totals_match": report.totals_match if report else None,
        "amount_in_words": {"text": po.amount_in_words_text, "value": to_str(po.amount_in_words_value)}
        if po and po.amount_in_words_value is not None else None,
        "low_confidence": sorted(po.low_confidence) if po else [],
        "table_strategy": po.table_strategy if po else "none",
        "pages": r.pages, "ocr_pages": r.ocr_pages, "quality": r.quality, "duration_ms": r.duration_ms,
    }
    return snap


def _draft_from_extraction(r: ExtractionResult) -> PODraft | None:
    if not r.readable or r.po is None:
        return None
    p = r.po
    return PODraft(p.po_number, p.po_date, p.vendor_name, p.document_total,
                   [LineDraft(li.sku, li.description, li.quantity, li.unit_price, li.line_total)
                    for li in p.line_items])


def _storage_key() -> str:
    now = _now()
    return f"po/{now:%Y}/{now:%m}/{uuid.uuid4().hex}.pdf"


def _store(storage: Storage, key: str, data: bytes) -> None:
    try:
        storage.put(key, data, "application/pdf")
    except StorageError as e:
        raise AppError(503, "storage_unavailable",
                       "We couldn't save the file right now. Please try again in a minute.") from e


def _cleanup(storage: Storage, key: str) -> None:
    """Compensating action: the DB write failed, so don't leave an orphan file behind."""
    try:
        storage.delete(key)
    except Exception:
        log.exception("orphan_file key=%s", key)  # logged for a later sweep; never fails the request


def _duplicate_file_error(db: Session, user: User, sha: str) -> AppError | None:
    existing = db.execute(select(PODocument).where(PODocument.sha256 == sha)).scalar_one_or_none()
    if not existing:
        return None
    err = AppError(409, "duplicate_file", "This exact file has already been uploaded.")
    if existing.po.created_by == user.id:
        err.issues = [{"existing_po_id": str(existing.po_id), "po_number": existing.po.po_number}]
    return err


def _duplicate_number_error(db: Session, user: User, number: str) -> AppError | None:
    existing = db.execute(select(PurchaseOrder).where(
        PurchaseOrder.po_number_key == po_number_key(number))).unique().scalar_one_or_none()
    if not existing:
        return None
    err = AppError(409, "duplicate_po_number",
                   f"PO number {number} already exists, so this file was not added again.")
    # Only the owner learns *which* PO it is - and gets a useful next step: the classic case
    # is the signed copy arriving after the unsigned one, which belongs on the existing PO.
    if existing.created_by == user.id:
        err.issues = [{"existing_po_id": str(existing.id), "po_number": existing.po_number,
                       "can_attach": existing.status in authz.EDITABLE}]
    return err


# --------------------------------------------------------------- commands
def create_from_upload(db: Session, storage: Storage, settings: Settings, user: User,
                       filename: str, data: bytes) -> PurchaseOrder:
    authz.require_creator(user)
    _validate_pdf_bytes(data, settings)
    sha = hashlib.sha256(data).hexdigest()
    if err := _duplicate_file_error(db, user, sha):
        raise err
    result = _run_extraction(data, settings)
    draft = _draft_from_extraction(result)
    if draft and draft.po_number and (err := _duplicate_number_error(db, user, draft.po_number)):
        raise err

    key = _storage_key()
    _store(storage, key, data)
    try:
        po = PurchaseOrder(created_by=user.id, status=Status.DRAFT, extraction_method=result.method)
        if draft:
            _apply(po, draft)
        db.add(po)
        db.flush()
        db.add(PODocument(po_id=po.id, storage_key=key, original_filename=_safe_name(filename),
                          size_bytes=len(data), sha256=sha, page_count=result.pages,
                          extraction_method=result.method, extraction=extraction_snapshot(result, draft),
                          uploaded_by=user.id))
        _event(db, po, user, "CREATED", None, Status.DRAFT,
               details={"source": "upload", "file": _safe_name(filename), "method": result.method,
                        "verdict": result.verdict})
        db.commit()
    except IntegrityError as e:
        db.rollback()
        _cleanup(storage, key)
        raise _integrity_to_conflict(e, draft.po_number if draft else None) from e
    except Exception:
        db.rollback()
        _cleanup(storage, key)
        raise
    log.info("po_uploaded po=%s method=%s verdict=%s ms=%s", po.id, result.method, result.verdict,
             result.duration_ms)
    return po


def attach_document(db: Session, storage: Storage, settings: Settings, user: User, po_id: uuid.UUID,
                    filename: str, data: bytes) -> PurchaseOrder:
    """Attach a newer copy (e.g. the signed one) to an existing PO instead of creating a duplicate."""
    authz.require_creator(user)
    po = authz.get_visible_po(db, user, po_id)
    authz.require_owner(user, po)
    _require_editable(po)
    _validate_pdf_bytes(data, settings)
    sha = hashlib.sha256(data).hexdigest()
    if err := _duplicate_file_error(db, user, sha):
        raise err
    result = _run_extraction(data, settings)
    draft = _draft_from_extraction(result)
    if draft and draft.po_number and po_number_key(draft.po_number) != po.po_number_key:
        raise AppError(422, "different_po",
                       f"This file is for PO {draft.po_number}, not {po.po_number}. It was not attached.")
    key = _storage_key()
    _store(storage, key, data)
    try:
        db.add(PODocument(po_id=po.id, storage_key=key, original_filename=_safe_name(filename),
                          size_bytes=len(data), sha256=sha, page_count=result.pages,
                          extraction_method=result.method, extraction=extraction_snapshot(result, draft),
                          uploaded_by=user.id))
        po.version += 1
        po.updated_at = _now()
        _event(db, po, user, "DOCUMENT_ATTACHED", po.status, po.status, details={"file": _safe_name(filename)})
        db.commit()
    except Exception:
        db.rollback()
        _cleanup(storage, key)
        raise
    db.refresh(po)
    return po


def create_manual(db: Session, user: User, d: PODraft) -> PurchaseOrder:
    authz.require_creator(user)
    if d.po_number and (err := _duplicate_number_error(db, user, d.po_number)):
        raise err
    po = PurchaseOrder(created_by=user.id, status=Status.DRAFT, extraction_method="manual")
    _apply(po, d)
    db.add(po)
    try:
        db.flush()
        _event(db, po, user, "CREATED", None, Status.DRAFT, details={"source": "manual"})
        db.commit()
    except IntegrityError as e:
        db.rollback()
        raise _integrity_to_conflict(e, d.po_number) from e
    return po


def _require_editable(po: PurchaseOrder) -> None:
    if po.status not in authz.EDITABLE:
        raise AppError(409, "locked",
                       f"This PO is {po.status} and locked. It can only be changed while DRAFT or REJECTED.")


def _require_version(po: PurchaseOrder, version: int | None) -> None:
    if version is not None and version != po.version:
        raise AppError(409, "stale_version",
                       "This PO changed since you opened it. Please reload and review it again.")


def update_po(db: Session, user: User, po_id: uuid.UUID, d: PODraft, version: int) -> PurchaseOrder:
    authz.require_creator(user)
    po = authz.get_visible_po(db, user, po_id, for_update=True)
    authz.require_owner(user, po)
    _require_editable(po)
    _require_version(po, version)
    changes = diff_drafts(draft_of(po), d)
    if not changes:
        return po
    _apply(po, d)
    po.version += 1
    po.updated_at = _now()
    _event(db, po, user, "EDITED", po.status, po.status, details={"changes": changes})
    try:
        db.commit()
    except IntegrityError as e:
        db.rollback()
        raise _integrity_to_conflict(e, d.po_number) from e
    return po


def _transition(db: Session, po: PurchaseOrder, *, from_statuses: tuple[str, ...], to_status: str,
                expected_version: int, extra_where=(), values: dict) -> None:
    """The atomic compare-and-set every status change goes through."""
    res = db.execute(
        update(PurchaseOrder)
        .where(PurchaseOrder.id == po.id, PurchaseOrder.status.in_(from_statuses),
               PurchaseOrder.version == expected_version, *extra_where)
        .values(status=to_status, version=PurchaseOrder.version + 1, updated_at=_now(), **values)
        .execution_options(synchronize_session=False))
    if res.rowcount != 1:
        db.rollback()
        raise AppError(409, "conflict", "Someone else changed this PO a moment ago. Please reload it.")


def submit_po(db: Session, user: User, po_id: uuid.UUID, version: int | None) -> PurchaseOrder:
    authz.require_creator(user)
    po = authz.get_visible_po(db, user, po_id, for_update=True)
    authz.require_owner(user, po)
    if po.status not in authz.EDITABLE:
        raise AppError(409, "invalid_state", f"Only DRAFT or REJECTED POs can be submitted (this one is {po.status}).")
    _require_version(po, version)
    # Checks run again here on what the DATABASE holds - not on anything the browser claims.
    report = check_draft(db, draft_of(po), po)
    if not report.ok_to_submit:
        raise AppError(422, "checks_failed", "Fix the highlighted problems before submitting.",
                       issues=[i.__dict__ for i in report.blocking])
    from_status = po.status
    _transition(db, po, from_statuses=authz.EDITABLE, to_status=Status.SUBMITTED, expected_version=po.version,
                values={"submitted_at": _now(), "decided_by": None, "decided_at": None, "rejection_reason": None})
    _event(db, po, user, "RESUBMITTED" if from_status == Status.REJECTED else "SUBMITTED",
           from_status, Status.SUBMITTED)
    db.commit()
    return _reload(db, po)


def decide_po(db: Session, user: User, po_id: uuid.UUID, *, approve: bool, version: int | None,
              reason: str | None = None) -> PurchaseOrder:
    authz.require_approver(user)                    # 403: role
    po = authz.get_visible_po(db, user, po_id)      # 404: can't see it
    authz.require_not_own(user, po)                 # 403: segregation of duties
    if po.status != Status.SUBMITTED:               # 409: wrong state (e.g. second approve)
        word = "approved" if po.status == Status.APPROVED else po.status.lower()
        raise AppError(409, "invalid_state",
                       f"This PO is already {word}." if po.status in (Status.APPROVED, Status.REJECTED)
                       else f"Only SUBMITTED POs can be decided (this one is {po.status}).")
    _require_version(po, version)
    if approve:
        report = check_draft(db, draft_of(po), po)
        if not report.ok_to_submit:  # defence in depth: never approve numbers that don't add up
            raise AppError(409, "checks_failed", "This PO no longer passes its checks and can't be approved.",
                           issues=[i.__dict__ for i in report.blocking])
    to_status = Status.APPROVED if approve else Status.REJECTED
    _transition(db, po, from_statuses=(Status.SUBMITTED,), to_status=to_status,
                expected_version=po.version,
                extra_where=(PurchaseOrder.created_by != user.id,),  # SoD again, inside the UPDATE itself
                values={"decided_by": user.id, "decided_at": _now(),
                        "rejection_reason": None if approve else reason})
    _event(db, po, user, "APPROVED" if approve else "REJECTED", Status.SUBMITTED, to_status, remark=reason)
    db.commit()
    return _reload(db, po)


def _reload(db: Session, po: PurchaseOrder) -> PurchaseOrder:
    db.expire_all()
    return db.execute(select(PurchaseOrder).where(PurchaseOrder.id == po.id)).unique().scalar_one()


def _integrity_to_conflict(e: IntegrityError, number: str | None) -> AppError:
    msg = str(e.orig).lower()
    if "po_number_key" in msg or "uq_po_number_key" in msg:
        return AppError(409, "duplicate_po_number", f"PO number {number} already exists.")
    if "sha256" in msg:
        return AppError(409, "duplicate_file", "This exact file has already been uploaded.")
    log.error("integrity_error %s", msg[:300])
    return AppError(409, "conflict", "That change conflicts with existing data. Please reload and try again.")


def _safe_name(name: str | None) -> str:
    name = (name or "document.pdf").replace("\\", "/").split("/")[-1]
    name = re.sub(r"[^A-Za-z0-9._ \-()]", "_", name)[:200]
    return name or "document.pdf"


def count_by_status(db: Session, user: User) -> dict[str, int]:
    rows = db.execute(select(PurchaseOrder.status, func.count()).where(authz.visible_filter(user))
                      .group_by(PurchaseOrder.status)).all()
    return {s: 0 for s in Status.ALL} | {s: n for s, n in rows}
