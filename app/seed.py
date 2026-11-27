"""The four review accounts from the brief. Idempotent: creates missing users only."""
from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import User
from .security import hash_password

log = logging.getLogger("app.seed")

USERS = [
    # username,   full name,                         creator, approver
    ("creator1", "Ananya Iyer (Ops Executive)", True, False),
    ("creator2", "Rahul Mehta (Ops Executive)", True, False),
    ("approver1", "Meera Kapoor (Finance Manager)", False, True),
    ("lead1", "Vikram Rao (Ops Lead)", True, True),
]


def seed_users(db: Session, password: str, *, reset_passwords: bool = False) -> list[str]:
    if len(password) < 10:
        raise ValueError("SEED_PASSWORD must be at least 10 characters.")
    changed = []
    for username, name, creator, approver in USERS:
        u = db.execute(select(User).where(User.username == username)).scalar_one_or_none()
        if u is None:
            db.add(User(username=username, full_name=name, password_hash=hash_password(password),
                        is_creator=creator, is_approver=approver))
            changed.append(f"created {username}")
        elif reset_passwords:
            u.password_hash = hash_password(password)
            changed.append(f"reset {username}")
    db.commit()
    for c in changed:
        log.info("seed %s", c)
    return changed
