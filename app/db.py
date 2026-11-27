"""Engine, sessions, and the bits of schema that live in the database itself.

Rules that matter for money and audit are enforced *in Postgres*, not only in
Python, so a bug or a hand-written SQL statement can't break them:

* UNIQUE(po_number_key)           - no duplicate PO numbers, race-proof
* CHECK(decided_by <> created_by) - nobody can approve/reject their own PO
* trigger on po_events            - history is append-only (no UPDATE/DELETE/TRUNCATE)
"""
from __future__ import annotations

import logging
from collections.abc import Iterator
from decimal import Decimal

from sqlalchemy import String, TypeDecorator, create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.types import Numeric

from .config import get_settings

log = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


class Money(TypeDecorator):
    """Exact decimal storage on every backend.

    Postgres gets NUMERIC(18, scale). SQLite (local dev/tests only) has no real
    decimal type and would round-trip through float, so there we store text.
    """
    impl = Numeric
    cache_ok = True

    def __init__(self, scale: int = 2):
        super().__init__()
        self.scale = scale

    def load_dialect_impl(self, dialect):
        if dialect.name == "sqlite":
            return dialect.type_descriptor(String(40))
        return dialect.type_descriptor(Numeric(18, self.scale, asdecimal=True))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        value = Decimal(value)
        return format(value, "f") if dialect.name == "sqlite" else value

    def process_result_value(self, value, dialect):
        return None if value is None else Decimal(str(value))


_engine: Engine | None = None
_SessionLocal: sessionmaker | None = None


def get_engine() -> Engine:
    global _engine, _SessionLocal
    if _engine is None:
        s = get_settings()
        kwargs: dict = {"pool_pre_ping": True}  # Neon/Supabase drop idle connections
        if s.database_url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False}
        else:
            kwargs.update(pool_size=s.db_pool_size, max_overflow=2, pool_recycle=300, pool_timeout=10,
                          connect_args={"connect_timeout": 5, "prepare_threshold": None})
        _engine = create_engine(s.database_url, **kwargs)
        if _engine.dialect.name == "sqlite":
            @event.listens_for(_engine, "connect")
            def _fk_on(dbapi_conn, _):  # SQLite ignores foreign keys unless asked
                dbapi_conn.execute("PRAGMA foreign_keys=ON")
        _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False, autoflush=False)
    return _engine


def reset_engine() -> None:
    """Tests swap databases; drop the cached engine."""
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine, _SessionLocal = None, None


def session_factory() -> sessionmaker:
    get_engine()
    assert _SessionLocal is not None
    return _SessionLocal


def get_db() -> Iterator[Session]:
    db = session_factory()()
    try:
        yield db
    finally:
        db.close()


_PG_APPEND_ONLY = [
    """CREATE OR REPLACE FUNCTION po_events_append_only() RETURNS trigger AS $$
       BEGIN RAISE EXCEPTION 'po_events is append-only: % is not allowed', TG_OP; END;
       $$ LANGUAGE plpgsql""",
    "DROP TRIGGER IF EXISTS po_events_no_change ON po_events",
    """CREATE TRIGGER po_events_no_change BEFORE UPDATE OR DELETE ON po_events
       FOR EACH ROW EXECUTE FUNCTION po_events_append_only()""",
    "DROP TRIGGER IF EXISTS po_events_no_truncate ON po_events",
    """CREATE TRIGGER po_events_no_truncate BEFORE TRUNCATE ON po_events
       FOR EACH STATEMENT EXECUTE FUNCTION po_events_append_only()""",
]
_SQLITE_APPEND_ONLY = [
    """CREATE TRIGGER IF NOT EXISTS po_events_no_update BEFORE UPDATE ON po_events
       BEGIN SELECT RAISE(ABORT, 'po_events is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS po_events_no_delete BEFORE DELETE ON po_events
       BEGIN SELECT RAISE(ABORT, 'po_events is append-only'); END""",
]


def init_schema() -> None:
    """Create tables and DB-level guards. Idempotent; safe on every boot."""
    from . import models  # noqa: F401  (register tables)

    engine = get_engine()
    Base.metadata.create_all(engine)
    statements = _PG_APPEND_ONLY if engine.dialect.name == "postgresql" else _SQLITE_APPEND_ONLY
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            # Several app instances booting at once must not race on DDL.
            conn.execute(text("SELECT pg_advisory_xact_lock(727274)"))
        for stmt in statements:
            conn.execute(text(stmt))
    log.info("schema_ready dialect=%s", engine.dialect.name)


def ping() -> None:
    with get_engine().connect() as conn:
        conn.execute(text("SELECT 1"))
