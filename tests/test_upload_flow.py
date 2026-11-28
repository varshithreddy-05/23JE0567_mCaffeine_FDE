"""Upload -> review -> submit, over HTTP, with the brief's sample files."""
from __future__ import annotations

import os

import pytest
from conftest import FIXTURES, sample, upload

OCR_ON = os.environ.get("TEST_OCR") == "true"


def test_sample1_upload_prefills_draft_and_stores_pdf(client, users):
    r = upload(client, users["creator1"], "sample_1_digital.pdf")
    assert r.status_code == 201, r.text
    po = r.json()
    assert po["status"] == "DRAFT" and po["extraction_method"] == "text_layer"
    assert (po["po_number"], po["po_date"], po["po_date_display"]) == ("PO-2026-001", "2026-11-15", "15-11-2026")
    assert po["document_total"] == "254200.00" and len(po["line_items"]) == 5
    assert po["checks"]["totals_match"] is True and po["checks"]["ok_to_submit"] is True
    # original PDF comes back from storage, byte for byte
    pdf = client.get(po["document"]["url"], headers=users["creator1"])
    assert pdf.status_code == 200 and pdf.content == sample("sample_1_digital.pdf")
    # ...and only for people who may see the PO
    assert client.get(po["document"]["url"], headers=users["creator2"]).status_code == 404


def test_pdf_links_are_authorized_short_lived_and_tamper_proof(client, users):
    """The page's iframe can't send the Bearer header, so it asks for a signed link."""
    po = upload(client, users["creator1"], "sample_1_digital.pdf").json()
    link = f"/api/pos/{po['id']}/document/link"
    assert client.get(link).status_code == 401
    assert client.get(link, headers=users["creator2"]).status_code == 404  # same rule as the PO itself
    r = client.get(link, headers=users["creator1"])
    assert r.status_code == 200 and r.json()["expires_in"] == 60 and r.headers["cache-control"] == "no-store"
    url = r.json()["url"]
    pdf = client.get(url)  # no login needed: the signature is the permission
    assert pdf.status_code == 200 and pdf.content == sample("sample_1_digital.pdf")
    assert client.get(url[:-1] + ("0" if url[-1] != "0" else "1")).status_code == 404  # tampered signature
    from app.config import get_settings
    from app.storage import get_storage
    storage = get_storage(get_settings())
    key = url.split("/api/files/")[1].split("?")[0]
    assert client.get(storage.signed_url(key, -1)).status_code == 404  # expired
    assert client.get(f"/api/files/{key}?exp=9999999999&sig=x").status_code == 404  # forged


def test_sample2_mismatch_blocks_submit_and_highlights_total(client, users):
    c1 = users["creator1"]
    po = upload(client, c1, "sample_2_mismatch.pdf").json()
    assert po["checks"]["totals_match"] is False
    issue = next(i for i in po["checks"]["issues"] if i["code"] == "po_math")
    assert issue["field"] == "document_total"
    assert client.post(f"/api/pos/{po['id']}/submit", headers=c1).status_code == 422
    # creator corrects the total -> approver sees that it differs from the PDF
    body = {k: po[k] for k in ("po_number", "po_date", "vendor_name", "line_items")}
    po = client.put(f"/api/pos/{po['id']}", headers=c1,
                    json={**body, "version": po["version"], "document_total": "1,24,500.00"}).json()
    assert po["checks"]["ok_to_submit"]
    po = client.post(f"/api/pos/{po['id']}/submit", headers=c1).json()
    seen = client.get(f"/api/pos/{po['id']}", headers=users["approver1"]).json()
    change = next(c for c in seen["changes_vs_pdf"] if c["field"] == "document_total")
    assert (change["from"], change["to"]) == ("142500.00", "124500.00")


def test_sample3_resent_copy_is_stopped(client, users):
    assert upload(client, users["creator1"], "sample_1_digital.pdf").status_code == 201
    # someone else forwards the signed copy: stopped, and told nothing about whose PO it is
    r = upload(client, users["creator2"], "sample_3_resent.pdf")
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "duplicate_po_number" and "PO-2026-001 already exists" in err["message"]
    assert "issues" not in err
    # the owner gets a next step: attach the signed copy to their existing PO instead
    r = upload(client, users["creator1"], "sample_3_resent.pdf")
    hint = r.json()["error"]["issues"][0]
    assert r.status_code == 409 and hint["can_attach"] is True
    r = client.post(f"/api/pos/{hint['existing_po_id']}/document", headers=users["creator1"],
                    files={"file": ("sample_3_resent.pdf", sample("sample_3_resent.pdf"), "application/pdf")})
    assert r.status_code == 201 and r.json()["document"]["versions"] == 2
    assert r.json()["history"][-1]["action"] == "DOCUMENT_ATTACHED"


def test_exact_same_file_twice_is_stopped(client, users):
    upload(client, users["creator1"], "sample_2_mismatch.pdf")
    r = upload(client, users["creator2"], "sample_2_mismatch.pdf")
    assert r.status_code == 409 and r.json()["error"]["code"] == "duplicate_file"


@pytest.mark.skipif(OCR_ON, reason="OCR enabled: sample 4 gets read instead")
def test_sample4_without_ocr_is_empty_draft_with_clear_message(client, users):
    r = upload(client, users["creator1"], "sample_4_garbled.pdf")
    po = r.json()
    assert r.status_code == 201 and po["extraction_method"] == "manual"
    assert po["po_number"] is None and po["line_items"] == []   # no garbage in the form
    assert "can't be read automatically" in po["document"]["extraction"]["message"]


@pytest.mark.skipif(not OCR_ON, reason="set TEST_OCR=true (needs tesseract)")
def test_sample4_with_ocr_goes_through_the_same_checks(client, users):
    po = upload(client, users["creator1"], "sample_4_garbled.pdf").json()
    assert po["extraction_method"] == "ocr" and po["po_number"] == "PO-2026-005"
    assert po["checks"]["ok_to_submit"] and po["checks"]["totals_match"] is True
    assert po["document"]["extraction"]["amount_in_words"]["value"] == "191400.00"
    assert po["document"]["extraction"]["low_confidence"] == ["line_items.2.sku"]
    assert client.post(f"/api/pos/{po['id']}/submit", headers=users["creator1"]).status_code == 200


def test_rejects_non_pdf_and_oversize(client, users):
    r = client.post("/api/pos/upload", headers=users["creator1"],
                    files={"file": ("x.pdf", b"hello, I am not a pdf", "application/pdf")})
    assert r.status_code == 415
    r = upload(client, users["creator1"], "corrupt.pdf", (FIXTURES / "corrupt.pdf").read_bytes())
    assert r.status_code == 422 and r.json()["error"]["code"] == "unreadable_pdf"
    big = b"%PDF-1.4\n" + b"0" * (6 * 1024 * 1024)
    r = upload(client, users["creator1"], "big.pdf", big)
    assert r.status_code == 413


def test_approver_cannot_upload(client, users):
    assert upload(client, users["approver1"], "sample_1_digital.pdf").status_code == 403


def test_live_validate_endpoint_matches_submit_rules(client, users):
    r = client.post("/api/validate", headers=users["creator1"], json={
        "po_number": "PO-X", "po_date": "31-02-2026", "vendor_name": "V", "document_total": "abc",
        "line_items": [{"sku": "A", "quantity": "2", "unit_price": "10", "line_total": "25"}]})
    fields = {(i["field"], i["code"]) for i in r.json()["issues"]}
    assert ("po_date", "invalid_date") in fields and ("document_total", "invalid_number") in fields
    assert ("line_items.0.line_total", "line_math") in fields and not r.json()["ok_to_submit"]


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["database"] == "ok"
    assert "X-Request-ID" in r.headers


def test_health_reports_503_when_db_is_down(client, monkeypatch):
    from app import db as dbmod

    def boom():
        raise ConnectionError("db down")
    monkeypatch.setattr(dbmod, "ping", boom)
    r = client.get("/health")
    assert r.status_code == 503 and r.json()["database"] == "unreachable"


def test_unexpected_errors_are_friendly_with_reference(client, users, monkeypatch):
    from app import services

    def boom(*a, **k):
        raise RuntimeError("secret internal detail")
    monkeypatch.setattr(services, "count_by_status", boom)
    r = client.get("/api/pos", headers=users["creator1"])
    body = r.json()["error"]
    assert r.status_code == 500 and "secret" not in r.text and "Traceback" not in r.text
    assert body["request_id"] == r.headers["X-Request-ID"] and body["request_id"] in body["message"]


def test_production_refuses_unsafe_config():
    from app.config import Settings
    bad = Settings(env="production", database_url="sqlite:///x.db", storage_backend="local")
    with pytest.raises(RuntimeError) as e:
        bad.assert_safe_for_production()
    msg = str(e.value)
    assert "DATABASE_URL" in msg and "STORAGE_BACKEND" in msg
    ok = Settings(env="production", database_url="postgresql://u:p@h/db", storage_backend="supabase",
                  supabase_url="https://x.supabase.co", supabase_service_key="k")
    ok.assert_safe_for_production()
    assert ok.database_url.startswith("postgresql+psycopg://")


def test_pasted_secrets_are_cleaned_and_bad_keys_refused():
    from app.config import Settings
    s = Settings(supabase_url=' "https://x.supabase.co" \n', supabase_service_key="\u200bsb_secret_abc\n")
    assert s.supabase_url == "https://x.supabase.co" and s.supabase_service_key == "sb_secret_abc"
    bad = Settings(env="production", database_url="postgresql://u:p@h/db", storage_backend="supabase",
                   supabase_url="https://x.supabase.co", supabase_service_key="sb_secret_a”b")
    with pytest.raises(RuntimeError, match="non-ASCII"):
        bad.assert_safe_for_production()


def test_storage_failures_never_escape_as_500():
    """Found in production: a mis-pasted key raised UnicodeEncodeError inside httpx."""
    from app.storage import StorageError, SupabaseStorage
    s = SupabaseStorage("https://x.supabase.co", "sb_secret_a”b", "po-documents")
    assert s.check() is False and s.last_error == "UnicodeEncodeError"
    with pytest.raises(StorageError):
        s.put("k.pdf", b"%PDF-", "application/pdf")


def test_deep_health_reports_storage_problem_as_503(client, monkeypatch):
    from app import storage
    from app.storage import SupabaseStorage
    monkeypatch.setattr(storage, "_storage", SupabaseStorage("https://x.supabase.co", "sb_secret_a”b", "b"))
    r = client.get("/health?deep=1")
    assert r.status_code == 503 and r.json()["storage"] == "unreachable"
    assert r.json()["storage_error"] == "UnicodeEncodeError" and "sb_secret" not in r.text
