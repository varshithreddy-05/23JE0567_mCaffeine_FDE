"""Authentication: who is calling? (Authorization - what may they do - is in authz.py.)

* Passwords: bcrypt, cost 12. Chosen over argon2 because argon2's default 64 MB
  per hash is a real risk on a 512 MB free-tier box during a login burst.
* Sessions: random 256-bit token; only its SHA-256 is stored. Server-side, so
  logout and deactivation work instantly.
* One login per browser TAB, sent only as `Authorization: Bearer`. The page keeps
  its token in sessionStorage. There is deliberately no session cookie: a cookie
  is shared by every tab, so logging in as approver1 in one tab silently turned
  the creator1 tab next to it into approver1 while it still showed "creator1"
  (found in review). Bearer-only also removes CSRF by construction - the browser
  never attaches the token on its own. The cost (JS can read the token) is
  limited by a strict CSP on the page (main.py) and a 12-hour expiry.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import bcrypt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .db import get_db
from .errors import AppError
from .logging_conf import user_ctx
from .models import AuthSession, User

# A real bcrypt hash used to burn the same time when the username doesn't exist,
# so response time doesn't reveal which usernames are valid.
_DUMMY_HASH = bcrypt.hashpw(b"timing-equaliser", bcrypt.gensalt(12))


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(get_settings().bcrypt_rounds)).decode()


def verify_password(password: str, hashed: str | None) -> bool:
    pw = password.encode()
    if len(pw) > 72:  # bcrypt's hard limit; bcrypt>=5 raises instead of truncating
        return False
    if not hashed:
        bcrypt.checkpw(pw, _DUMMY_HASH)
        return False
    return bcrypt.checkpw(pw, hashed.encode())


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(db: Session, user: User) -> tuple[str, datetime]:
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(hours=get_settings().session_ttl_hours)
    db.add(AuthSession(token_hash=_token_hash(token), user_id=user.id, expires_at=expires))
    db.commit()
    return token, expires


def revoke_session(db: Session, token: str) -> None:
    s = db.get(AuthSession, _token_hash(token))
    if s and s.revoked_at is None:
        s.revoked_at = datetime.now(timezone.utc)
        db.commit()


def bearer_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    return (auth[7:].strip() or None) if auth.lower().startswith("bearer ") else None


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# Declared so /api/docs shows an "Authorize" button (paste the token from /api/auth/login).
# auto_error=False: a missing header must reach our own friendly 401, not FastAPI's 403.
_bearer_scheme = HTTPBearer(auto_error=False, description="The `token` returned by POST /api/auth/login")


def current_user(request: Request, db: Session = Depends(get_db),
                 _: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme)) -> User:
    """Rule 1: a request with no valid login is refused with 401."""
    token = bearer_token(request)
    if not token:
        raise AppError(401, "not_authenticated", "Please log in.")
    sess = db.execute(select(AuthSession).where(AuthSession.token_hash == _token_hash(token))).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    if sess is None or sess.revoked_at is not None or _aware(sess.expires_at) <= now or not sess.user.is_active:
        raise AppError(401, "session_expired", "Your session has expired. Please log in again.")
    user_ctx.set(sess.user.username)
    request.state.username = sess.user.username  # for the access log (contextvars don't cross threads)
    return sess.user


class LoginThrottle:
    """5 failed logins per username+IP in 15 minutes -> 429. In-memory: fine for one
    instance; with several instances this would move to the database or Redis."""

    def __init__(self, limit: int = 5, window_s: int = 900):
        self.limit, self.window = limit, window_s
        self._fails: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def _key(self, username: str, ip: str) -> str:
        return f"{username.lower()}|{ip}"

    def check(self, username: str, ip: str) -> None:
        with self._lock:
            q = self._fails[self._key(username, ip)]
            cutoff = time.monotonic() - self.window
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= self.limit:
                retry = int(q[0] + self.window - time.monotonic()) + 1
                raise AppError(429, "too_many_attempts",
                               f"Too many failed attempts. Try again in {max(1, retry // 60)} minute(s).",
                               headers={"Retry-After": str(retry)})

    def fail(self, username: str, ip: str) -> None:
        with self._lock:
            self._fails[self._key(username, ip)].append(time.monotonic())

    def succeed(self, username: str, ip: str) -> None:
        with self._lock:
            self._fails.pop(self._key(username, ip), None)


login_throttle = LoginThrottle()
