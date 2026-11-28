"""Every rule in brief section 3, exercised over HTTP exactly like curl/Postman would.

No test here touches the UI - the point is that the server alone enforces the rules.
"""
from __future__ import annotations

import threading

import pytest
from conftest import PASSWORD, login, make_po


# --- Rule 1: no valid login -> 401 ----------------------------------------
@pytest.mark.parametrize("method,path", [
    ("get", "/api/pos"), ("post", "/api/pos"), ("get", "/api/auth/me"),
    ("post", "/api/pos/00000000-0000-0000-0000-000000000000/approve"),
    ("post", "/api/pos/00000000-0000-0000-0000-000000000000/reject"),
    ("get", "/api/pos/00000000-0000-0000-0000-000000000000/document"),
])
def test_no_login_is_401(client, method, path):
    r = getattr(client, method)(path)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "not_authenticated"


def test_garbage_and_revoked_tokens_are_401(client):
    assert client.get("/api/pos", headers={"Authorization": "Bearer nope"}).status_code == 401
    h = login(client, "creator1")
    assert client.get("/api/pos", headers=h).status_code == 200
    client.post("/api/auth/logout", headers=h)
    assert client.get("/api/pos", headers=h).status_code == 401  # server-side session: logout is real


def test_wrong_password_same_message_for_unknown_user(client):
    a = client.post("/api/auth/login", json={"username": "creator1", "password": "wrong-password"})
    b = client.post("/api/auth/login", json={"username": "nobody", "password": "wrong-password"})
    assert a.status_code == b.status_code == 401
    assert a.json()["error"]["message"] == b.json()["error"]["message"]


def test_login_throttle(client):
    for _ in range(5):
        client.post("/api/auth/login", json={"username": "creator2", "password": "bad-password"})
    r = client.post("/api/auth/login", json={"username": "creator2", "password": PASSWORD})
    assert r.status_code == 429 and "Retry-After" in r.headers


def test_two_people_in_two_tabs_stay_two_people(client):
    """Found in review: with a shared session cookie, logging in as approver1 in a second tab
    silently turned the creator1 tab into approver1. Each login is now its own token."""
    tab_a = login(client, "creator1")
    mine = make_po(client, tab_a, number="PO-TAB-A")
    tab_b = login(client, "approver1")  # a later login elsewhere must not affect tab A
    assert client.get("/api/auth/me", headers=tab_a).json()["user"]["username"] == "creator1"
    assert client.get("/api/auth/me", headers=tab_b).json()["user"]["username"] == "approver1"
    assert [p["id"] for p in client.get("/api/pos?view=mine", headers=tab_a).json()["items"]] == [mine["id"]]
    assert client.get(f"/api/pos/{mine['id']}", headers=tab_b).status_code == 404  # a draft: not the approver's
    client.post("/api/auth/logout", headers=tab_b)  # logging out one tab ends only that tab
    assert client.get("/api/auth/me", headers=tab_b).status_code == 401
    assert client.get("/api/auth/me", headers=tab_a).status_code == 200


def test_no_session_cookie_and_cookies_are_ignored(client):
    """Bearer only: the browser never attaches the token by itself, so CSRF can't happen."""
    r = client.post("/api/auth/login", json={"username": "creator1", "password": PASSWORD})
    assert r.status_code == 200 and "set-cookie" not in r.headers
    client.cookies.set("po_session", r.json()["token"])  # even a valid token is refused as a cookie
    try:
        assert client.get("/api/auth/me").status_code == 401
    finally:
        client.cookies.clear()


def test_page_has_a_strict_csp(client):
    csp = client.get("/").headers["content-security-policy"]
    assert "default-src 'self'" in csp and "object-src 'none'" in csp
    script_src = next(d for d in csp.split("; ") if d.startswith("script-src"))
    assert "'unsafe-inline'" not in script_src and "https://cdn.jsdelivr.net/npm/alpinejs@3.14.1/" in script_src


# --- Rule 2: only approvers approve/reject (403) -------------------------
def test_creator_cannot_approve_or_reject(client, users):
    po = make_po(client, users["creator1"], submit=True)
    for who in ("creator1", "creator2"):
        r = client.post(f"/api/pos/{po['id']}/approve", headers=users[who])
        assert r.status_code == 403 and r.json()["error"]["code"] == "approver_role_required"
        r = client.post(f"/api/pos/{po['id']}/reject", headers=users[who], json={"reason": "no"})
        assert r.status_code == 403


# --- Rule 3: nobody decides their own PO, whatever their roles -----------
def test_lead_cannot_approve_or_reject_own_po(client, users):
    po = make_po(client, users["lead1"], number="PO-LEAD-1", submit=True)
    r = client.post(f"/api/pos/{po['id']}/approve", headers=users["lead1"])
    assert r.status_code == 403 and r.json()["error"]["code"] == "own_po"
    r = client.post(f"/api/pos/{po['id']}/reject", headers=users["lead1"], json={"reason": "self"})
    assert r.status_code == 403
    # ...but another approver can, and lead1 can decide other people's POs.
    assert client.post(f"/api/pos/{po['id']}/approve", headers=users["approver1"]).status_code == 200
    other = make_po(client, users["creator1"], number="PO-C1-9", submit=True)
    assert client.post(f"/api/pos/{other['id']}/approve", headers=users["lead1"]).status_code == 200


def test_database_itself_refuses_self_approval(client, users):
    """Third layer: even a buggy code path can't record a self-decision."""
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    from app.db import get_engine
    po = make_po(client, users["lead1"], number="PO-DB-SOD", submit=True)
    with pytest.raises(IntegrityError):
        with get_engine().begin() as conn:
            conn.execute(text("UPDATE purchase_orders SET status='APPROVED', decided_by=created_by WHERE id=:i"),
                         {"i": po["id"].replace("-", "") if get_engine().dialect.name == "sqlite" else po["id"]})


# --- Rule 4: creators see/edit/submit only their own; 404 for others -----
def test_creator_cannot_see_or_touch_other_creators_po(client, users):
    po = make_po(client, users["creator1"], number="PO-PRIV-1")
    pid = po["id"]
    c2 = users["creator2"]
    assert client.get(f"/api/pos/{pid}", headers=c2).status_code == 404
    assert client.get(f"/api/pos/{pid}/document", headers=c2).status_code == 404
    assert client.get(f"/api/pos/{pid}/history", headers=c2).status_code == 404
    assert client.put(f"/api/pos/{pid}", headers=c2, json={"version": 1, "po_number": "X"}).status_code == 404
    assert client.post(f"/api/pos/{pid}/submit", headers=c2).status_code == 404
    listed = [p["id"] for p in client.get("/api/pos", headers=c2).json()["items"]]
    assert pid not in listed
    # Unknown id and someone else's id look identical: no probing.
    unknown = client.get("/api/pos/00000000-0000-0000-0000-000000000001", headers=c2)
    assert unknown.status_code == 404 and unknown.json()["error"]["message"] == "PO not found."


def test_edit_only_in_draft_or_rejected(client, users):
    c1 = users["creator1"]
    po = make_po(client, c1, number="PO-LOCK-1", submit=True)
    r = client.put(f"/api/pos/{po['id']}", headers=c1, json={"version": po["version"], "po_number": "PO-LOCK-1",
                                                              "vendor_name": "Changed"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "locked"
    client.post(f"/api/pos/{po['id']}/approve", headers=users["approver1"])
    po = client.get(f"/api/pos/{po['id']}", headers=c1).json()
    r = client.put(f"/api/pos/{po['id']}", headers=c1, json={"version": po["version"], "vendor_name": "Late"})
    assert r.status_code == 409  # APPROVED is final


def test_approver_cannot_edit_contents(client, users):
    po = make_po(client, users["creator1"], number="PO-APED-1", submit=True)
    r = client.put(f"/api/pos/{po['id']}", headers=users["approver1"], json={"version": po["version"]})
    assert r.status_code == 403
    # lead1 is a creator too, but not THIS PO's creator
    r = client.put(f"/api/pos/{po['id']}", headers=users["lead1"], json={"version": po["version"]})
    assert r.status_code == 403 and r.json()["error"]["code"] == "not_owner"


# --- Rule 5: only SUBMITTED can be decided; second approve -> 409 --------
def test_double_approve_is_409(client, users):
    po = make_po(client, users["creator1"], number="PO-DBL-1", submit=True)
    a = users["approver1"]
    assert client.post(f"/api/pos/{po['id']}/approve", headers=a).status_code == 200
    r = client.post(f"/api/pos/{po['id']}/approve", headers=a)
    assert r.status_code == 409 and "already approved" in r.json()["error"]["message"]
    assert client.post(f"/api/pos/{po['id']}/reject", headers=a, json={"reason": "late"}).status_code == 409


def test_cannot_decide_a_draft(client, users):
    po = make_po(client, users["lead1"], number="PO-DRAFT-1")
    # approver1 can't even see someone else's draft
    assert client.post(f"/api/pos/{po['id']}/approve", headers=users["approver1"]).status_code == 404


def test_concurrent_approvals_only_one_wins(client, users):
    """Two approvers click Approve at the same instant: exactly one succeeds."""
    po = make_po(client, users["creator1"], number="PO-RACE-1", submit=True)
    results = []
    barrier = threading.Barrier(2)

    def go(who):
        barrier.wait()
        results.append(client.post(f"/api/pos/{po['id']}/approve", headers=users[who]).status_code)

    threads = [threading.Thread(target=go, args=(w,)) for w in ("approver1", "lead1")]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == [200, 409]
    hist = client.get(f"/api/pos/{po['id']}/history", headers=users["creator1"]).json()["items"]
    assert [h["action"] for h in hist].count("APPROVED") == 1


def test_stale_version_cannot_be_approved(client, users):
    """Approver opened v2; it was rejected, edited and resubmitted (v5). Approving v2 must fail."""
    c1, a = users["creator1"], users["approver1"]
    po = make_po(client, c1, number="PO-STALE-1", submit=True)
    seen_version = po["version"]
    client.post(f"/api/pos/{po['id']}/reject", headers=users["lead1"], json={"reason": "qty wrong"})
    cur = client.get(f"/api/pos/{po['id']}", headers=c1).json()
    cur = client.put(f"/api/pos/{po['id']}", headers=c1, json={**_body(cur), "vendor_name": "Acme Pkg"}).json()
    client.post(f"/api/pos/{po['id']}/submit", headers=c1, json={"version": cur["version"]})
    r = client.post(f"/api/pos/{po['id']}/approve", headers=a, json={"version": seen_version})
    assert r.status_code == 409 and r.json()["error"]["code"] == "stale_version"


# --- Rule 6: rejection needs a reason ------------------------------------
@pytest.mark.parametrize("body", [{}, {"reason": ""}, {"reason": "   "}])
def test_reject_requires_reason(client, users, body):
    po = make_po(client, users["creator1"], number="PO-RSN-1", submit=True)
    r = client.post(f"/api/pos/{po['id']}/reject", headers=users["approver1"], json=body)
    assert r.status_code == 422
    assert client.get(f"/api/pos/{po['id']}", headers=users["approver1"]).json()["status"] == "SUBMITTED"


# --- Rule 7: approvers see SUBMITTED from all creators, never drafts ------
def test_approver_visibility(client, users):
    d = make_po(client, users["creator1"], number="PO-VIS-D")
    s1 = make_po(client, users["creator1"], number="PO-VIS-S1", submit=True)
    s2 = make_po(client, users["creator2"], number="PO-VIS-S2", submit=True)
    ids = {p["id"] for p in client.get("/api/pos", headers=users["approver1"]).json()["items"]}
    assert {s1["id"], s2["id"]} <= ids and d["id"] not in ids
    assert client.get(f"/api/pos/{d['id']}", headers=users["approver1"]).status_code == 404
    queue = client.get("/api/pos?view=queue", headers=users["approver1"]).json()["items"]
    assert {p["id"] for p in queue} == {s1["id"], s2["id"]}
    assert client.get("/api/pos?view=queue", headers=users["creator1"]).status_code == 403


# --- Full flow + history ---------------------------------------------------
def _body(po: dict) -> dict:
    return {"version": po["version"], "po_number": po["po_number"], "po_date": po["po_date"],
            "vendor_name": po["vendor_name"], "document_total": po["document_total"], "line_items": po["line_items"]}


def test_reject_fix_resubmit_approve_with_history(client, users):
    c1, a = users["creator1"], users["approver1"]
    po = make_po(client, c1, number="PO-FLOW-1", total="1000", submit=True)
    r = client.post(f"/api/pos/{po['id']}/reject", headers=a, json={"reason": "Rate should be ₹90", "version": po["version"]})
    assert r.status_code == 200 and r.json()["status"] == "REJECTED"
    po = client.get(f"/api/pos/{po['id']}", headers=c1).json()
    assert po["rejection_reason"] == "Rate should be ₹90" and po["permissions"]["can_edit"]
    fixed = _body(po) | {"document_total": "900", "line_items": [
        {"sku": "MC-1", "description": "Thing", "quantity": "10", "unit_price": "90", "line_total": "900"}]}
    po = client.put(f"/api/pos/{po['id']}", headers=c1, json=fixed).json()
    po = client.post(f"/api/pos/{po['id']}/submit", headers=c1, json={"version": po["version"]}).json()
    assert po["status"] == "SUBMITTED"
    po = client.post(f"/api/pos/{po['id']}/approve", headers=a, json={"version": po["version"]}).json()
    assert po["status"] == "APPROVED" and po["decided_by"]["username"] == "approver1"
    actions = [(h["action"], h["actor"]["username"]) for h in po["history"]]
    assert actions == [("CREATED", "creator1"), ("SUBMITTED", "creator1"), ("REJECTED", "approver1"),
                       ("EDITED", "creator1"), ("RESUBMITTED", "creator1"), ("APPROVED", "approver1")]
    rejected = next(h for h in po["history"] if h["action"] == "REJECTED")
    assert rejected["remark"] == "Rate should be ₹90" and rejected["at"]
    edited = next(h for h in po["history"] if h["action"] == "EDITED")
    assert {c["field"] for c in edited["details"]["changes"]} >= {"document_total", "line_items.0.unit_price"}


def test_history_is_append_only_in_the_database(client, users):
    from sqlalchemy import text
    from sqlalchemy.exc import DatabaseError

    from app.db import get_engine
    make_po(client, users["creator1"], number="PO-HIST-1", submit=True)
    for stmt in ("UPDATE po_events SET remark='tampered'", "DELETE FROM po_events"):
        with pytest.raises(DatabaseError):
            with get_engine().begin() as conn:
                conn.execute(text(stmt))
    # and there is simply no API route to change history
    assert client.delete("/api/pos/x/history", headers=users["creator1"]).status_code in (404, 405)


def test_submit_blocked_until_checks_pass_server_side(client, users):
    c1 = users["creator1"]
    po = make_po(client, c1, number="PO-BAD-1", total="1500")  # lines add to 1000
    r = client.post(f"/api/pos/{po['id']}/submit", headers=c1)
    assert r.status_code == 422 and r.json()["error"]["code"] == "checks_failed"
    assert any(i["code"] == "po_math" for i in r.json()["error"]["issues"])


def test_duplicate_po_number_any_status_any_creator(client, users):
    make_po(client, users["creator1"], number="PO-DUP-1")
    r = client.post("/api/pos", headers=users["creator2"], json={"po_number": "po dup 1", "vendor_name": "Y"})
    assert r.status_code == 409
    msg = r.json()["error"]["message"]
    assert "already exists" in msg and "creator1" not in msg and "Acme" not in msg
    assert "issues" not in r.json()["error"]  # creator2 doesn't learn which PO it is
