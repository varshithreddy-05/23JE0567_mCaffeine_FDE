# Deploying (free tiers, no credit card)

About 20 minutes. You need GitHub, Neon, Supabase and Render accounts.

## 1. Database: Neon

1. Go to neon.tech → **New project** (region: Singapore / `ap-southeast-1`).
2. Copy the **connection string**: `postgresql://user:pass@ep-xxx.ap-southeast-1.aws.neon.tech/neondb?sslmode=require`. The pooled (`-pooler`) host works too; the app turns off server-side prepared statements for that.
3. You don't need to create tables. The app creates its tables, constraints and the append-only trigger on boot.

Neon suspends compute when idle. The first query afterwards is slower but works, and `/health` shows the latency.

## 2. File storage: Supabase

1. Go to supabase.com → **New project**.
2. **Storage → New bucket**: name it `po-documents` and leave **Public bucket OFF** (it must be private).
3. **Project Settings → API**: copy the **Project URL** and the **service_role / secret key**. This key bypasses row-level security. It lives only in the server's environment and is never sent to the browser.

Supabase pauses a project after about 7 days with no activity. The `keep-alive` GitHub workflow calls `/health?deep=1` daily (it checks storage too), which prevents that. If the project does pause, resume it from the dashboard.

## 3. App: Render

1. Push this repo to GitHub, as a public repo named `23JE0567_mCaffeine_FDE`.
2. In Render: **New + → Blueprint →** select the repo. `render.yaml` defines a free Docker web service with `/health` as its health check.
3. When prompted, enter the secrets:
   - `DATABASE_URL` = the Neon string
   - `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`
   - `SEED_PASSWORD` = the password for the four review accounts (at least 10 characters). Write it in the README.
4. Deploy. The first build takes about 4 minutes because it installs Tesseract. Then open `https://<name>.onrender.com/health`. It should return `"database":"ok"`, and `?deep=1` should also return `"storage":"ok"`.
5. In GitHub: **Settings → Secrets and variables → Actions → Variables**, add `APP_URL = https://<name>.onrender.com` so the keep-alive job knows what to ping.

## 4. Smoke test (2 min)

1. Log in as `creator1` and upload `samples/sample_1_digital.pdf`. Five lines and the totals should match.
2. Upload sample 2. The PO total should be highlighted.
3. Upload sample 3. You should get "already exists".
4. Upload sample 4. It should be read by OCR, with MC-042 highlighted.
5. Submit sample 1.
6. Log in as `approver1` and approve it. Use a second tab if you like: each tab has its own login.
7. Log in as `lead1`, create and submit a PO, and confirm that lead1 can't approve it.

## Secrets hygiene

- `.env` is git-ignored, and `.env.example` holds variable names only.
- The production app refuses to start with SQLite or local disk storage (`config.assert_safe_for_production`).
- To rotate a key: change it on Render. A deploy restarts the service; nothing is cached in the code.
