"""Test harness.

Runs against SQLite by default (zero setup). Set TEST_DATABASE_URL to a Postgres
URL to run the identical suite against Postgres - CI does both, because the
real guarantees (CHECK, UNIQUE, triggers, row locks) are Postgres features.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SAMPLES = ROOT / "samples"
FIXTURES = ROOT / "tests" / "fixtures"
PASSWORD = "test-password-123"


def sample(name: str) -> bytes:
    return (SAMPLES / name).read_bytes()


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from sqlalchemy import text

    pg_url = os.environ.get("TEST_DATABASE_URL")
    env = {
        "ENV": "test", "DATABASE_URL": pg_url or f"sqlite:///{tmp_path}/test.db",
        "STORAGE_BACKEND": "local", "LOCAL_STORAGE_DIR": str(tmp_path / "storage"),
        "COOKIE_SECURE": "false", "AUTO_SEED_USERS": "true", "SEED_PASSWORD": PASSWORD,
        "BCRYPT_ROUNDS": "4", "OCR_ENABLED": os.environ.get("TEST_OCR", "false"),
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    from app import db as dbmod
    from app import storage
    from app.config import get_settings
    from app.security import login_throttle

    get_settings.cache_clear()
    dbmod.reset_engine()
    storage.set_storage(None)
    login_throttle._fails.clear()
    if pg_url:
        with dbmod.get_engine().begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))

    from app.main import create_app
    with TestClient(create_app()) as c:
        yield c
    dbmod.reset_engine()


def login(client, username: str) -> dict:
    r = client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


@pytest.fixture
def users(client):
    return {u: login(client, u) for u in ("creator1", "creator2", "approver1", "lead1")}


def upload(client, headers, name: str, data: bytes | None = None):
    data = data if data is not None else sample(name)
    return client.post("/api/pos/upload", headers=headers, files={"file": (name, data, "application/pdf")})


def make_po(client, headers, number="PO-T-001", total="1000.00", lines=None, submit=False):
    lines = lines if lines is not None else [
        {"sku": "MC-1", "description": "Thing", "quantity": "10", "unit_price": "100", "line_total": "1000"}]
    r = client.post("/api/pos", headers=headers, json={
        "po_number": number, "po_date": "15-11-2026", "vendor_name": "Acme Packaging",
        "document_total": total, "line_items": lines})
    assert r.status_code == 201, r.text
    po = r.json()
    if submit:
        r = client.post(f"/api/pos/{po['id']}/submit", headers=headers, json={"version": po["version"]})
        assert r.status_code == 200, r.text
        po = r.json()
    return po
