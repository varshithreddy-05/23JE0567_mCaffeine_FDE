from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..errors import AppError
from ..models import User
from ..schemas import LoginIn
from ..security import (COOKIE_NAME, _extract_token, create_session, current_user, login_throttle, revoke_session,
                        verify_password)
from ..serializers import user_dict

router = APIRouter(prefix="/api/auth", tags=["auth"])
log = logging.getLogger("app.auth")


@router.post("/login")
def login(body: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)):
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
    s = get_settings()
    response.set_cookie(COOKIE_NAME, token, httponly=True, secure=s.cookie_secure, samesite="lax",
                        max_age=s.session_ttl_hours * 3600, path="/")
    log.info("login_ok username=%s", user.username)
    # The token is also returned so API clients (curl/Postman) can use `Authorization: Bearer`.
    return {"user": user_dict(user), "token": token, "expires_at": expires.isoformat()}


@router.post("/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    token, _ = _extract_token(request)
    if token:
        revoke_session(db, token)
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/me")
def me(user: User = Depends(current_user)):
    return {"user": user_dict(user)}
