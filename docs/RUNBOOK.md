# Runbook: "Approve is failing and 12 POs need clearing by noon"

Monday morning, the Finance Manager says the Approve button fails. The goal is to find the cause in minutes, not to guess.

## 1. Read the message on her screen (30 s)

Every error the app shows is specific. Ask her to read it out, or send a screenshot.

| What she sees | Meaning | Fix |
|---|---|---|
| "You created this PO, so someone else has to approve or reject it." (403) | She raised these POs herself, for example while covering for Ops on Friday. **This is the control working.** | Another approver decides them. Don't weaken the rule. |
| "This PO is already approved" / "Someone else changed this PO a moment ago" (409) | A colleague got there first, or the page is stale. | Reload. The history shows who acted and when. |
| "This PO changed since you opened it" (409) | It was rejected, edited and resubmitted after she opened it. | Reload and review the new version. |
| "Your session has expired" (401) | The session lasts 12 hours. | Log in again. |
| "Something went wrong… share reference **a1b2c3d4**" (500) | A real fault. | Go to step 3 with that reference. |
| The page spins, then a network error | The app is asleep or down. | Step 2. |

## 2. Open `/health` (30 s)

```
curl -s "https://po-desk-0dol.onrender.com/health?deep=1"
```

- `200 {"status":"ok","database":"ok","db_latency_ms":4,"version":"9f1c2ab…"}`: the app and the database are fine, so the problem is in the request (step 3).
- `503 {"database":"unreachable"}`: the database is down or misconfigured. Check:
  - Neon or Supabase status
  - whether the project was paused (Supabase pauses after a week idle — resume it in the dashboard)
  - whether `DATABASE_URL` was changed or rotated
- `"storage":"unreachable"`: uploads and PDF previews fail, but **approvals do not need storage** and still work.
- `version` tells you which commit is live. If it changed over the weekend, a deploy is the first suspect: roll back from Render's *Deploys* tab.
- The first call taking ~50 s is a Render free-tier cold start, not an outage.

## 3. Find the request in the logs (2 min)

Render → service → **Logs**. Every line is JSON and carries a `request_id`. Search for the reference from her screen, or filter with `"path": "/api/pos/` and `"status": 5`.

```json
{"ts":"…","level":"ERROR","logger":"app.errors","msg":"unhandled_error type=OperationalError",
 "request_id":"a1b2c3d4","exc":"Traceback … too many connections …"}
```

The access line for the same request shows who sent it, which endpoint and status, and how long it took. The `app.audit` lines (`po_approved po=… by=approver1`) show which approvals did succeed.

## 4. Check the config (2 min)

On Render → *Environment*, compare against `.env.example`:

- `DATABASE_URL` points at the right project.
- `ENV=production`. If config is unsafe, the app refuses to start, and the log says exactly which variable is wrong.
- `SUPABASE_*` are set. They are only needed for uploads and viewing PDFs.

## 5. Common causes, ranked by likelihood

1. **The database paused, or its credentials were rotated.** `/health` returns 503. Resume the project or fix `DATABASE_URL`; redeploy isn't needed.
2. **A bad deploy.** `version` changed and 500s started at deploy time. Roll back.
3. **She created the POs.** 403 with a clear message. Route them to another approver (lead1).
4. **Connection exhaustion on the pooler.** `OperationalError` in the logs. Lower `DB_POOL_SIZE`, use Neon's pooled endpoint, then restart.

## 6. After noon

Write up the cause with its `request_id`s, and add a test that would have caught it.
