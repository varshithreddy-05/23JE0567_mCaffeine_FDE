# PO Desk — PEP Brands FDE Technical Assignment

**Admission number:** 23JE0567 · **Name:** Mavillapally Sai Varshith Reddy

**Live:** https://po-desk-0dol.onrender.com · health: [/health](https://po-desk-0dol.onrender.com/health) · API docs: [/api/docs](https://po-desk-0dol.onrender.com/api/docs)

| Login | Role | Password |
|---|---|---|
| `creator1` | Creator | `<SEED_PASSWORD>` | noddyreddy@123
| `creator2` | Creator | same |
| `approver1` | Approver | same |
| `lead1` | Creator + Approver | same |

> Render's free tier sleeps when idle — the first request can take ~50 s.

## What works

| Part | Status |
|---|---|
| Core A — login, roles, status flow, history | Done. Every rule is enforced by the server and covered by HTTP-level tests (see the table below). |
| Core B — public URL, hosted DB, object storage, `/health`, errors, secrets | Done. Postgres (Neon), private Supabase bucket with 60-second signed links, JSON logs with request IDs. |
| Part 1 L1 — digital PDF → header, total, checks, review form | Done. Samples 1–3 read in ~25 ms. |
| Part 1 L2 — line items | Done, including wrapped descriptions, multi-page tables and `INR`/`Rs.`/`₹` amounts. |
| Optional OCR challenge (sample 4) | Done. Read with Tesseract and checked three ways (line maths, total, amount in words). |

**Tests:** 99 tests, run on SQLite and on Postgres 16 with OCR enabled (`.github/workflows/ci.yml`). They cover every access rule, the four samples, and PDFs I made myself: a different template, a 40-line PO over two pages, a tilted faint scan, a PDF that isn't a PO, and a corrupt file (`scripts/make_test_pdfs.py`).

## Run locally

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
brew install tesseract          # optional: OCR (apt-get install tesseract-ocr on Linux)
cp .env.example .env            # fill in: ENV=development, DATABASE_URL=sqlite:///./local-dev.db,
                                # STORAGE_BACKEND=local, AUTO_SEED_USERS=true, SEED_PASSWORD=...
.venv/bin/uvicorn app.main:app --reload      # http://localhost:8000
.venv/bin/pytest                             # add TEST_DATABASE_URL=postgresql+psycopg://... for Postgres
.venv/bin/python -m app.cli extract samples/sample_4_garbled.pdf   # prints what the PDF reader sees
```

To deploy (Neon + Supabase + Render, all free, no card), follow [docs/DEPLOY.md](docs/DEPLOY.md).

## Architecture and request journey

```mermaid
flowchart LR
  B[Browser<br/>Alpine.js SPA] -- HTTPS, Bearer token (one per tab) --> R[Render<br/>FastAPI in Docker<br/>+ Tesseract]
  R -- SQL --> N[(Neon Postgres<br/>UNIQUE / CHECK / trigger)]
  R -- REST, service key --> S[(Supabase Storage<br/>private bucket)]
  B -. 60-second signed URL .-> S
```

**What happens when a creator uploads a PDF:**

1. **Browser.** The page checks the type and the 5 MB limit, then sends `POST /api/pos/upload` (multipart) with this tab's session token in `Authorization: Bearer`.
2. **Middleware.** `BodySizeLimit` refuses an oversized `Content-Length` with 413 before the body is read. `RequestContextMiddleware` gives the request an ID used in every log line and every error.
3. **Authentication** (`security.current_user`). It hashes the token and looks the session up in the database, so it returns 401 if the session has expired or been revoked. Roles are re-read from `users`, so a role change applies immediately.
4. **Service** (`services.create_from_upload`):
   1. `require_creator`, or 403.
   2. Check that the file starts with `%PDF-` and is at most 5 MB.
   3. Take its SHA-256. If the exact same file was uploaded before, return 409.
   4. **Extract** (`extraction/pipeline.py`): for each page, read the text layer, run the quality gate, OCR the page if the text is missing or garbled, then run the layout parser.
   5. Pre-check the PO number for duplicates (409).
5. **Storage.** The file goes to Supabase Storage under a key the server generates (`po/2026/11/<uuid>.pdf`), never the uploaded file name.
6. **Database, in one transaction:** a `purchase_orders` row (DRAFT), its line items, a `po_documents` row with the extraction frozen as JSON, and a `CREATED` history event. The `UNIQUE(po_number_key)` constraint has the final say on duplicates. **If the insert fails** (for example, two uploads of the same PO at the same moment), the stored file is deleted again as a compensating step, so no orphan file is left behind.
7. **Response.** `201` with the PO, the live check results and what this user may do next. The review page shows the PDF through `GET /api/pos/{id}/document`, which runs the same visibility check and then redirects to a signed URL that expires after 60 seconds.

## Telling a readable PDF from an unreadable one

The brief says to check whether the text *makes sense*, not how much there is. Sample 4 has 374 characters of text, but all of it is noise. Each page is scored on three independent signals (`extraction/quality.py`):

1. **Characters.** The share of characters a PO could contain. Sample 4 scores 11 %; the threshold is 90 %.
2. **Words.** The share of tokens that look like real words (vowels, no long consonant runs, acronyms allowed). Sample 4 scores 0 %.
3. **PO vocabulary.** The readable pages together must mention at least two PO words (order, total, qty, vendor…). This catches a clean PDF that simply isn't a PO.

What happens next depends on the verdict:

- `ok`: the page is parsed from its text layer.
- `no_text` (a scan) or `garbled`: the page is OCR'd.
- If OCR is off or also fails, the PO is saved as a DRAFT with **empty fields** and a plain message ("…can't be read automatically, please type the details"). The form is never filled with garbage.

The decision is made per page, so a digital PO with a scanned second page is still read ("hybrid").

### OCR: how it works and where it fails

1. Render the page at 300 DPI and run Tesseract 5 (`psm 3`; the code comment explains why `psm 11` was rejected).
2. **Correct the tilt.** The angle is estimated by fitting a slope through each line Tesseract found, and the *word boxes* are rotated back. A 1.5° tilt moves the end of a table row by more than a line height, so without this correction rows fall apart.
3. The OCR words go through **the same parser and the same checks** as text-layer words.
4. OCR-only repairs inside numbers: `₹` misread as `%`, and `O`/`l`/`S` misread as `0`/`1`/`5`. Every repair is flagged.
5. **Numbers are verified by arithmetic.** A misread that still satisfies qty × price = amount, with lines summing to the total, is vanishingly unlikely. Numbers that pass those checks are un-flagged. The **amount in words** ("One Lakh Ninety-One Thousand Four Hundred") is parsed as a third, independent check.
6. Text fields have no checksum (an `MCC-027` SKU, `50m!` for `50ml`). They are highlighted yellow for a person to compare with the PDF.

Where OCR fails:

- handwriting
- pages rotated by 90° (OSD isn't enabled)
- very low-resolution phone photos
- tables with no header row (the regex fallback only handles one-line rows)
- discount or tax columns (line maths assumes qty × price = amount)

The free host has 512 MB, so OCR runs one page at a time, and at most 3 pages per PDF.

## Access control: status codes and where each check lives

All rules are in **[app/authz.py](app/authz.py)**, and every route reaches them through [app/services.py](app/services.py). The UI only hides buttons.

| Code | When | Where |
|---|---|---|
| **401** | No session, or an expired or revoked one (logout really logs you out) | `security.current_user` ([security.py:84](app/security.py:84)) |
| **403** | Wrong role (creator approving, approver editing) | `require_approver` / `require_creator` ([authz.py:56-65](app/authz.py:56)) |
| **403** | Deciding your own PO, whatever roles you hold | `require_not_own` ([authz.py:73](app/authz.py:73)), **again** in the UPDATE's `WHERE created_by <> :me` ([services.py:463](app/services.py:463)), **and** a DB `CHECK (decided_by <> created_by)` ([models.py:70](app/models.py:70)) |
| **404** | Someone else's PO, or one that doesn't exist | `get_visible_po` ([authz.py:46](app/authz.py:46)) |
| **409** | A valid action in the wrong state: second approve, editing a SUBMITTED PO, a stale version, a duplicate PO number | `services.decide_po` / `_transition` ([services.py:409](app/services.py:409)) |
| **422** | Rejecting without a reason; submitting a PO that fails its checks | `schemas.RejectIn`, `services.submit_po` |

**Why 404 and not 403 for other people's POs.** Saying "forbidden" confirms that the ID exists. With 404, a creator can't tell whether `PO X` exists. The list and the get-by-ID calls share **one SQL filter** (`visible_filter`), so they can never disagree. For decisions the checks run in this order: role (403) → visibility (404) → your own PO (403) → state (409). Checking the role first means a non-approver learns nothing about any PO.

**Approvals are atomic.** Each status change is `UPDATE … WHERE id=? AND status='SUBMITTED' AND version=?`, written in the same transaction as its history row. When two approvers click at once, one gets 200 and the other 409; a test races two threads to prove it. The approve request also carries the **version the approver looked at**: if the PO was rejected, edited and resubmitted in the meantime, an approve sent from the old page is refused.

**History is append-only in the database itself.** A Postgres trigger rejects `UPDATE`, `DELETE` and `TRUNCATE` on `po_events` ([db.py:104](app/db.py:104)). Timestamps come from the database clock.

## Key decisions

- **No LLM for reading PDFs.** The parser is deterministic and local, so supplier documents never leave our infrastructure and no model can invent a plausible number. Every number is checked anyway.
- **One layout parser, two word sources.** There are no per-vendor templates. The parser reads labels (value beside or below the label) and table columns (taken from the header row; each word is assigned by position *and* type, so `Extract` can never land in the Qty column).
- **The approver sees what the creator changed compared with the PDF.** The original extraction is stored and never changed. If a creator "fixes" sample 2's total to make the check pass, Finance sees `PDF says ₹1,42,500.00 → submitted ₹1,24,500.00`.
- **Duplicates, in layers:**
  - a normalised `UNIQUE` key, so `PO-2026-001`, `po 2026 001` and `PO–2026–001` count as the same number
  - a file SHA-256
  - a warning when the vendor, date and total match an existing PO under a different number
  The duplicate message never reveals whose PO it is. Only the *owner* is offered "attach this signed copy to your existing PO" — usually what a re-sent copy really is.
- **Money** is `Decimal` and `NUMERIC(18,2)` (unit price 4 dp, for labels priced at ₹0.375). It travels in JSON as strings, so no float ever touches a rupee. Dates are stored ISO and shown DD-MM-YYYY.
- **Server-side sessions** (only a SHA-256 of the token is stored), bcrypt cost 12 (argon2's default 64 MB per hash is risky on a 512 MB box), login throttle.
- **One login per browser tab, no cookie** (changed after review). With a session cookie, every tab shares one login: signing in as approver1 in a second tab silently turned the creator1 tab into approver1, still showing creator1's name. Its POs "vanished" and actions went out under the wrong person. Now the token lives in the tab's `sessionStorage` and is sent as `Authorization: Bearer`. Two people can work side by side, logout ends only that tab, and CSRF is impossible because the browser never attaches the token itself. The trade-off is that JavaScript can read the token, so the page has a strict CSP (no inline scripts, only our files and the pinned Alpine build), renders values only with `x-text`, and sessions expire after 12 hours. The PDF iframe can't send a header, so it asks for a 60-second signed link. A tab also re-fetches when you return to it, so an approval made elsewhere shows up straight away.
- **Checks have one source of truth.** The browser asks `POST /api/validate` as you type. Submit re-checks what is *in the database*, not what the browser sent.

**Libraries:** FastAPI, SQLAlchemy 2, psycopg 3, Pydantic, pdfplumber (MIT — chosen over PyMuPDF, which is AGPL), pytesseract + Tesseract 5, bcrypt, httpx, Alpine.js (from a CDN), pytest. No starter template.

## Known limitations and what I'd do next

**Limitations**

- Tables are created with `create_all`; there are no migrations yet. Next: Alembic.
- The login throttle is in memory, which is fine for one instance. Next: move it to Postgres or Redis.
- OCR runs inside the request (~1 s per page). At volume it would move to a Postgres job queue (`SKIP LOCKED`).
- Line maths doesn't model tax or discount columns. Currency is INR only.
- An abandoned DRAFT can't be deleted. Keeping it is deliberate for audit; a future "discard" would be a status, not a delete.

**Next**

- Notifications by email or Slack.
- A read-only *auditor* role.
- An inbound email address for POs.
- Checks against vendor rate contracts ("₹180 for HY-203 is 6 % above contract").

Operations runbook for "Approve is failing and 12 POs are due by noon": [docs/RUNBOOK.md](docs/RUNBOOK.md). AI session export: [ai-session/](ai-session/).
