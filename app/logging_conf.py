"""Structured JSON logs to stdout - what Render/any host's log viewer shows.

Each line: timestamp, level, message, request_id, user, plus extras. One
access line per request with method, path, status and duration. Filter the
host's logs by a request_id from a user's error message to see exactly what
happened.
"""
from __future__ import annotations

import json
import logging
import sys
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

request_id_ctx: ContextVar[str] = ContextVar("request_id", default="-")
user_ctx: ContextVar[str] = ContextVar("user", default="-")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": request_id_ctx.get(),
            "user": user_ctx.get(),
        }
        if hasattr(record, "username"):
            entry["user"] = record.username
        for k in ("method", "path", "status", "duration_ms", "client"):
            if hasattr(record, k):
                entry[k] = getattr(record, k)
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    for noisy in ("uvicorn.access", "pdfminer", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


access_log = logging.getLogger("app.access")


class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        from .errors import unhandled_handler  # local import: errors imports this module

        incoming = "".join(c for c in request.headers.get("x-request-id", "") if c.isalnum() or c == "-")[:32]
        rid = incoming or uuid.uuid4().hex[:12]
        request_id_ctx.set(rid)
        user_ctx.set("-")
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception as exc:  # last line of defence: friendly 500 that still carries the request id
            response = await unhandled_handler(request, exc)
        if request.url.path != "/health" or response.status_code != 200:
            access_log.info(
                "request", extra={"method": request.method, "path": request.url.path,
                                  "status": response.status_code,
                                  "duration_ms": round((time.perf_counter() - start) * 1000, 1),
                                  "client": request.client.host if request.client else "-",
                                  "username": getattr(request.state, "username", "-")})
        response.headers["X-Request-ID"] = rid
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        return response
