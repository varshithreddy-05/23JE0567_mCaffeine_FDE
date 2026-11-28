"""App factory: middleware, error handlers, routers, the single-page UI."""
from __future__ import annotations

import hashlib
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import db as dbmod
from .config import get_settings
from .errors import AppError, app_error_handler, http_error_handler, unhandled_handler, validation_handler
from .logging_conf import RequestContextMiddleware, configure_logging
from .routes import auth, health, pos
from .storage import link_origin

log = logging.getLogger("app")
STATIC = Path(__file__).parent / "static"


def _bootstrap() -> None:
    """Create schema (retrying through a cold-starting Neon/Supabase), then seed review users."""
    s = get_settings()
    for attempt in range(1, 6):
        try:
            dbmod.init_schema()
            health.state["schema_ready"] = True
            break
        except Exception as e:
            log.error("schema_init_failed attempt=%s error=%s", attempt, str(e)[:200])
            time.sleep(min(2 ** attempt, 10))
    else:
        log.error("starting_without_database - /health will report 503 until the DB is reachable")
        return
    if s.auto_seed_users:
        if not s.seed_password:
            log.error("AUTO_SEED_USERS is on but SEED_PASSWORD is empty - not seeding")
            return
        from .seed import seed_users
        with dbmod.session_factory()() as db:
            seed_users(db, s.seed_password)


class RevalidatingStatic(StaticFiles):
    """Static files that the browser must revalidate (cheap 304s via ETag) instead of guessing."""

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


class BodySizeLimit:
    """Reject oversized uploads from the Content-Length header, before reading the body."""

    def __init__(self, app, max_bytes: int):
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] in ("POST", "PUT"):
            length = dict(scope["headers"]).get(b"content-length")
            if length and length.isdigit() and int(length) > self.max_bytes:
                body = json.dumps({"error": {"code": "file_too_large",
                                             "message": "The file is larger than the upload limit."}}).encode()
                await send({"type": "http.response.start", "status": 413,
                            "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def create_app() -> FastAPI:
    s = get_settings()
    configure_logging(s.log_level)
    s.assert_safe_for_production()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        log.info("starting version=%s env=%s storage=%s", s.app_version, s.env, s.storage_backend)
        _bootstrap()
        yield

    app = FastAPI(title="PEP Brands PO Desk", version=s.app_version, lifespan=lifespan,
                  docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json")
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(BodySizeLimit, max_bytes=s.max_upload_bytes + 256 * 1024)  # + multipart overhead
    app.add_exception_handler(AppError, app_error_handler)
    app.add_exception_handler(RequestValidationError, validation_handler)
    app.add_exception_handler(StarletteHTTPException, http_error_handler)
    app.add_exception_handler(Exception, unhandled_handler)
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(pos.router)
    app.mount("/static", RevalidatingStatic(directory=STATIC), name="static")

    # Cache-busting: asset URLs carry a hash of their content, so a deploy can never leave a
    # browser running last week's JavaScript against this week's API.
    asset_v = hashlib.sha256(b"".join((STATIC / f).read_bytes() for f in ("app.js", "styles.css"))).hexdigest()[:10]
    index_html = (STATIC / "index.html").read_text().replace("__ASSET_V__", asset_v)
    # The page holds each tab's session token in sessionStorage, so it must not run anyone
    # else's script: no inline scripts, only our files and the pinned Alpine build. Alpine
    # evaluates its x-* attributes with Function(), hence 'unsafe-eval'; every value on the
    # page is rendered with x-text (never as HTML), so nothing user-typed becomes markup.
    csp = "; ".join([
        "default-src 'self'",
        "script-src 'self' https://cdn.jsdelivr.net/npm/alpinejs@3.14.1/ 'unsafe-eval'",
        "style-src 'self'", "img-src 'self' data:", "connect-src 'self'",
        f"frame-src 'self' {link_origin(s)}".strip(),  # the signed PDF links
        "object-src 'none'", "base-uri 'none'", "form-action 'self'", "frame-ancestors 'self'",
    ])

    @app.get("/", include_in_schema=False)
    def index():
        return HTMLResponse(index_html, headers={"Cache-Control": "no-cache", "Content-Security-Policy": csp})

    return app


app = create_app()
