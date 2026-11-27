"""Authorization - every permission rule in the app lives in this file.

The UI hides buttons for convenience only. These functions are what actually
decide, and every route calls them, so the rules hold for curl and Postman too.

Status-code policy (README explains why):
  401  not logged in / session expired                     (security.current_user)
  403  logged in, but your ROLE can't do this action       (require_approver, require_creator, self-decision)
  404  the PO doesn't exist OR you aren't allowed to see it - deliberately
       indistinguishable, so IDs of other people's POs can't be probed
  409  allowed in principle, but not in the PO's current state (already approved, locked while submitted)

Check order for a decision: role (403) -> visibility (404) -> not-your-own (403) -> state (409).
Role first means a creator learns nothing about whether some PO id exists.
"""
from __future__ import annotations

import uuid

from sqlalchemy import Select, false, or_, select
from sqlalchemy.orm import Session

from .errors import AppError
from .models import PurchaseOrder, Status, User

# Approvers see everything that has entered the approval flow, never other people's drafts.
APPROVER_VISIBLE = (Status.SUBMITTED, Status.APPROVED, Status.REJECTED)
EDITABLE = (Status.DRAFT, Status.REJECTED)


def visible_filter(user: User):
    """THE visibility rule, as a SQL condition. Used by both list and get, so the two
    can never disagree (a classic bug: list is filtered, get-by-id is not)."""
    conds = []
    if user.is_creator:
        conds.append(PurchaseOrder.created_by == user.id)       # rule 4: creators see only their own
    if user.is_approver:
        conds.append(PurchaseOrder.status.in_(APPROVER_VISIBLE))  # rule 7: approvers see the queue
    return or_(*conds) if conds else false()


def visible_pos(user: User) -> Select:
    return select(PurchaseOrder).where(visible_filter(user))


def get_visible_po(db: Session, user: User, po_id: uuid.UUID, *, for_update: bool = False) -> PurchaseOrder:
    q = visible_pos(user).where(PurchaseOrder.id == po_id)
    if for_update:
        q = q.with_for_update(of=PurchaseOrder)
    po = db.execute(q).unique().scalar_one_or_none()
    if po is None:
        raise AppError(404, "not_found", "PO not found.")
    return po


def require_creator(user: User) -> None:
    if not user.is_creator:
        raise AppError(403, "creator_role_required", "Only creators can create or edit POs.")


def require_approver(user: User) -> None:
    """Rule 2: only approvers can approve or reject."""
    if not user.is_approver:
        raise AppError(403, "approver_role_required", "Only approvers can approve or reject POs.")


def require_owner(user: User, po: PurchaseOrder) -> None:
    """Rule 4: creators act only on their own POs (an approver who can *see* a PO still can't edit it)."""
    if po.created_by != user.id:
        raise AppError(403, "not_owner", "Only the person who created this PO can change it.")


def require_not_own(user: User, po: PurchaseOrder) -> None:
    """Rule 3: nobody approves or rejects a PO they created - whatever roles they hold."""
    if po.created_by == user.id:
        raise AppError(403, "own_po", "You created this PO, so someone else has to approve or reject it.")


def can_decide(user: User, po: PurchaseOrder) -> bool:
    return user.is_approver and po.created_by != user.id and po.status == Status.SUBMITTED


def can_edit(user: User, po: PurchaseOrder) -> bool:
    return user.is_creator and po.created_by == user.id and po.status in EDITABLE
