"""One error shape for the whole API, and no stack trace ever reaches a user.

    {"error": {"code": "own_po", "message": "You created this PO, so ...",
               "request_id": "a1b2c3d4", "issues": [...optional field issues...]}}

Every response carries an X-Request-ID. A 500 tells the user "quote reference
a1b2c3d4" - the same id is on the log line with the full traceback, so a
support conversation goes straight to the exact failure in the host's logs.
"""
from __future__ import annotations

import logging

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .logging_conf import request_id_ctx

log = logging.getLogger("app.errors")


class AppError(Exception):
    def __init__(self, status: int, code: str, message: str, *, issues: list | None = None,
                 headers: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.issues, self.headers = status, code, message, issues, headers


def _body(code: str, message: str, issues: list | None = None) -> dict:
    err = {"code": code, "message": message, "request_id": request_id_ctx.get()}
    if issues:
        err["issues"] = issues
    return {"error": err}


async def app_error_handler(_: Request, exc: AppError) -> JSONResponse:
    if exc.status >= 500:
        log.error("app_error code=%s message=%s", exc.code, exc.message)
    return JSONResponse(_body(exc.code, exc.message, exc.issues), status_code=exc.status, headers=exc.headers)


async def validation_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    issues = []
    for e in exc.errors():
        loc = [str(p) for p in e.get("loc", []) if p not in ("body", "query", "path")]
        issues.append({"field": ".".join(loc), "code": e.get("type", "invalid"), "severity": "error",
                       "message": e.get("msg", "Invalid value").removeprefix("Value error, ")})
    msg = issues[0]["message"] if len(issues) == 1 else "Some fields need attention."
    return JSONResponse(_body("invalid_request", msg, issues), status_code=422)


_HTTP_MESSAGES = {404: "Not found.", 405: "That action isn't allowed here.", 413: "The file is too large."}


async def http_error_handler(_: Request, exc: StarletteHTTPException) -> JSONResponse:
    msg = exc.detail if isinstance(exc.detail, str) and exc.status_code < 500 else _HTTP_MESSAGES.get(
        exc.status_code, "Request failed.")
    return JSONResponse(_body(f"http_{exc.status_code}", msg), status_code=exc.status_code)


async def unhandled_handler(_: Request, exc: Exception) -> JSONResponse:
    log.exception("unhandled_error type=%s", type(exc).__name__)
    rid = request_id_ctx.get()
    return JSONResponse(
        _body("internal_error", f"Something went wrong on our side. Please try again; if it keeps happening, "
                                f"share reference {rid} with the tech team."),
        status_code=500)
