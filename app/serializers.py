"""Turn rows into API JSON. Money as decimal strings, dates ISO (+ DD-MM-YYYY for display)."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from . import authz, services
from .dates import display as display_date
from .models import POEvent, PurchaseOrder, Status, User
from .money import to_str


def _ts(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()


def user_ref(u: User | None) -> dict | None:
    return None if u is None else {"id": str(u.id), "username": u.username, "full_name": u.full_name}


def user_dict(u: User) -> dict:
    return {**user_ref(u), "roles": u.roles}


def po_summary(po: PurchaseOrder, user: User) -> dict:
    return {
        "id": str(po.id), "po_number": po.po_number, "vendor_name": po.vendor_name,
        "po_date": po.po_date.isoformat() if po.po_date else None, "po_date_display": display_date(po.po_date),
        "document_total": to_str(po.document_total), "status": po.status, "created_by": user_ref(po.creator),
        "created_at": _ts(po.created_at), "updated_at": _ts(po.updated_at), "submitted_at": _ts(po.submitted_at),
        "decided_at": _ts(po.decided_at), "extraction_method": po.extraction_method,
        "is_mine": po.created_by == user.id, "can_decide": authz.can_decide(user, po),
    }


def event_dict(e: POEvent) -> dict:
    return {"id": e.id, "action": e.action, "from_status": e.from_status, "to_status": e.to_status,
            "remark": e.remark, "details": e.details, "actor": user_ref(e.actor), "at": _ts(e.created_at)}


def _permissions(user: User, po: PurchaseOrder) -> dict:
    why = None
    if not user.is_approver:
        why = None
    elif po.created_by == user.id:
        why = "You created this PO, so another approver has to decide it."
    elif po.status != Status.SUBMITTED:
        why = f"This PO is {po.status}."
    return {"can_edit": authz.can_edit(user, po), "can_submit": authz.can_edit(user, po),
            "can_decide": authz.can_decide(user, po), "decide_blocked_reason": why}


def po_detail(db: Session, po: PurchaseOrder, user: User) -> dict:
    current = services.draft_of(po)
    report = services.check_draft(db, current, po)
    doc = po.current_document
    document = None
    changes_vs_pdf: list[dict] = []
    if doc:
        ex = doc.extraction or {}
        document = {
            "id": str(doc.id), "filename": doc.original_filename, "size_bytes": doc.size_bytes,
            "page_count": doc.page_count, "uploaded_at": _ts(doc.uploaded_at), "url": f"/api/pos/{po.id}/document",
            "versions": len(po.documents),
            "extraction": {k: ex.get(k) for k in ("readable", "extraction_method", "verdict", "message",
                                                   "low_confidence", "amount_in_words", "quality", "duration_ms",
                                                   "ocr_pages", "table_strategy", "document_total",
                                                   "calculated_total", "totals_match")},
        }
        if snap := services.snapshot_draft(ex):
            # What the creator changed relative to the PDF. Shown to the approver: a creator
            # "fixing" the total to make the maths pass is exactly what Finance needs to see.
            changes_vs_pdf = services.diff_drafts(snap, current)
    return {
        **po_summary(po, user),
        "version": po.version, "currency": po.currency,
        "decided_by": user_ref(po.decider), "rejection_reason": po.rejection_reason,
        "line_items": [{"sku": li.sku, "description": li.description, "quantity": to_str(li.quantity),
                        "unit_price": to_str(li.unit_price), "line_total": to_str(li.line_total)}
                       for li in po.line_items],
        "checks": report.as_dict(),
        "document": document,
        "changes_vs_pdf": changes_vs_pdf,
        "history": [event_dict(e) for e in po.events],
        "permissions": _permissions(user, po),
    }
