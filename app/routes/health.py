"""/health - the first thing to open when someone says "the app is broken".

200 only when the app is up AND the database answers. 503 otherwise, with the
reason. `?deep=1` also checks object storage. The body says which build is
live and how slow the DB is - the two questions every incident starts with.
"""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .. import db as dbmod
from ..config import get_settings
from ..extraction.sources import ocr_available
from ..storage import get_storage

router = APIRouter(tags=["ops"])
log = logging.getLogger("app.health")
STARTED = time.time()
state = {"schema_ready": False}
DB_DEADLINE_S = 3.0
# The ping runs on its own small pool with a hard deadline. A *hung* database (accepting
# TCP but never answering) would otherwise hang /health itself - found by pausing the DB
# container: connect_timeout only covers new connections, not a pooled one mid-query.
_pinger = ThreadPoolExecutor(max_workers=2, thread_name_prefix="health-ping")


@router.get("/health")
def health(deep: bool = False):
    s = get_settings()
    body = {"status": "ok", "version": s.app_version, "env": s.env, "uptime_s": int(time.time() - STARTED),
            "ocr": "available" if (s.ocr_enabled and ocr_available()) else "off"}
    t = time.perf_counter()
    try:
        _pinger.submit(dbmod.ping).result(timeout=DB_DEADLINE_S)
        body["database"] = "ok"
        body["db_latency_ms"] = round((time.perf_counter() - t) * 1000, 1)
        if not state["schema_ready"]:  # DB was down at boot: finish setup now that it's back
            dbmod.init_schema()
            state["schema_ready"] = True
    except Exception as e:
        reason = f"no answer within {DB_DEADLINE_S:.0f}s" if isinstance(e, FutureTimeout) else \
            type(e).__name__ + ": " + str(e)[:200]
        log.error("health_db_unreachable error=%s", reason)
        body.update(status="error", database="unreachable",
                    hint="The app is running but can't reach the database. Check DATABASE_URL and the DB provider's status.")
        return JSONResponse(body, status_code=503)
    if deep:
        try:
            storage = get_storage(s)
            ok, reason = storage.check(), getattr(storage, "last_error", None)
        except Exception as e:  # even building the client must not turn /health into a 500
            log.exception("health_storage_check_crashed")
            ok, reason = False, type(e).__name__
        body["storage"] = "ok" if ok else "unreachable"
        if not ok:
            body["storage_error"] = reason
            body["hint"] = "Uploads and PDF previews will fail; approvals still work. Check SUPABASE_URL, " \
                           "SUPABASE_SERVICE_KEY and that the bucket exists."
            body["status"] = "degraded"
            return JSONResponse(body, status_code=503)
    return body
