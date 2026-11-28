from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import get_db
from ..errors import AppError
from ..models import User
from ..schemas import LoginIn
from ..security import bearer_token, create_session, current_user, login_throttle, revoke_session, verify_password
from ..serializers import user_dict

router = APIRouter(prefix="/api/auth", tags=["auth"])
log = logging.getLogger("app.auth")


@router.post("/login")
def login(body: LoginIn, request: Request, db: Session = Depends(get_db)):
    ip = request.client.host if request.client else "-"
    username = body.username.strip().lower()
    login_throttle.check(username, ip)
    user = db.execute(select(User).where(func.lower(User.username) == username)).scalar_one_or_none()
    ok = verify_password(body.password, user.password_hash if user else None)
    if not ok or not user.is_active:
        login_throttle.fail(username, ip)
        log.warning("login_failed username=%s ip=%s", username, ip)
        # Same message whether the user exists or not.
        raise AppError(401, "invalid_credentials", "Wrong username or password.")
    login_throttle.succeed(username, ip)
    token, expires = create_session(db, user)
    log.info("login_ok username=%s", user.username)
    # No cookie: the caller sends this as `Authorization: Bearer`. The web page keeps it in
    # sessionStorage, so each browser tab has its own login (see security.py for why).
    return {"user": user_dict(user), "token": token, "expires_at": expires.isoformat()}


@router.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    """Ends only the calling tab's session; other tabs (other people) stay logged in."""
    if token := bearer_token(request):
        revoke_session(db, token)
    return {"ok": True}


@router.get("/me")
def me(user: User = Depends(current_user)):
    return {"user": user_dict(user)}
