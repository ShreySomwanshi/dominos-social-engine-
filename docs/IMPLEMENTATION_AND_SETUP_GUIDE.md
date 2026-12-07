# Domino's Switzerland AI Social Media Engine — Complete Setup, Implementation & Troubleshooting Guide

This document explains **every component, connection, API/webhook, n8n workflow, database table, and real problem encountered & solved** during setup and pre-demo verification.

---

## 1. System Architecture & How Everything Connects

The Paid Trial runs as **3 Docker services** on a single internal Docker Compose bridge network (`docker-compose.yml`), keeping `PUBLISHING_MODE=PREVIEW_ONLY` enforced at all times:

```text
Browser (http://localhost:8000/dashboard)
   │
   ▼  (HTTP REST + JSON / FormData)
FastAPI Worker (dominos_worker :8000)
   ├──► PostgreSQL 16 (dominos_postgres :5432)   [10 tables, audit logs, guardrails, tokens]
   ├──► Local Media Disk (./media -> /app/media)  [PNGs, MP4s, .renderscript.json, .srt]
   ├──► n8n (dominos_n8n :5678 via http://n8n:5678/webhook/*)
   │       ├── Workflow 01: /webhook/run-research
   │       ├── Workflow 02: /webhook/run-planning
   │       └── Workflow 03: /webhook/run-production (with IF routing per stream)
   └──► External APIs (with free/mock fallbacks):
           ├── Apify (IG/TikTok) / yt-dlp (free TikTok) / CSV import
           ├── LLM: Gemini (3.5/3.8/2.5) -> Groq (openai/gpt-oss-120b) -> Deterministic fallback
           ├── Canva Connect OAuth2 + PKCE + Multi-layer PPTX import
           ├── Creatomate /v2/renders (or local 1080x1920 FFmpeg + Pixabay/Pexels B-roll)
           ├── TTS: Local GPU TTS -> ElevenLabs -> edge-tts (de-CH/fr-CH/en-GB) -> Gemini TTS
           ├── STT: Groq Whisper (whisper-large-v3-turbo) -> local faster-whisper -> .srt captions
           └── SMTP (smtplib STARTTLS/SSL) for Pending & Unpublished reminders
```

### How Container-to-Container Connections Work
1. **Dashboard -> Worker:** Your browser loads `http://localhost:8000/dashboard` and calls FastAPI endpoints (`/api/...`) on port `8000`.
2. **Worker -> n8n:** When you click a pipeline button on the dashboard, FastAPI calls `N8N_INTERNAL_URL` (`http://n8n:5678/webhook/...`) inside the Docker network.
3. **n8n -> Worker:** Each n8n workflow uses **HTTP Request** nodes pointing to `http://worker:8000/api/...` (Docker service DNS name `worker`, NOT `localhost`, because inside the `n8n` container `localhost` refers to n8n itself).
4. **Worker -> PostgreSQL:** FastAPI connects via `DATABASE_URL` (for Supabase Pro handover) or `POSTGRES_HOST=postgres` inside Docker (`psycopg` v3 with dict rows).
5. **Canva OAuth Redirect:** Browser redirects to Canva consent page and returns to `http://127.0.0.1:8000/api/canva/callback` (using `127.0.0.1` instead of `localhost` per Canva OAuth rules). Tokens are persisted in PostgreSQL `oauth_tokens` and mirrored to `./media/.canva_tokens.json`.

---

## 2. Step-by-Step Local Implementation & Setup

### Step A: Environment Configuration (`.env`)
1. Copy `.env.example` to `.env`.
2. Keep `MOCK_MODE=true` and `PUBLISHING_MODE=PREVIEW_ONLY` during Trial preview.
3. Key environment variables:
   - **Database:** `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `POSTGRES_PORT=5432` (or `DATABASE_URL` for Supabase Pro).
   - **n8n:** `N8N_PORT=5678`, `N8N_HOST=localhost`, `N8N_INTERNAL_URL=http://n8n:5678`, `GENERIC_TIMEZONE=Europe/Zurich`.
   - **LLMs:** `GEMINI_API_KEY`, `OPENAI_API_KEY`, `GROQ_API_KEY`, `GROQ_MODEL=openai/gpt-oss-120b`, or `LLM_BASE_URL` + `LLM_MODEL` for local GPU vLLM/Ollama.
   - **Scraping & Media:** `APIFY_API_TOKEN`, `CANVA_CLIENT_ID`, `CANVA_CLIENT_SECRET`, `CANVA_REDIRECT_URI`, `CREATOMATE_API_KEY`, `USE_CREATOMATE_CLOUD=false` (set `true` only on paid Creatomate plan), `PIXABAY_API_KEY` / `PEXELS_API_KEY`, `ELEVENLABS_API_KEY`, `FAL_KEY`.
   - **Live SMTP Reminders:** `SMTP_HOST`, `SMTP_PORT=587`, `SMTP_USER`, `SMTP_PASS` (16-char Google App Password for Gmail), `SMTP_FROM`, `SMTP_USE_TLS=true`.

### Step B: Start Docker Stack & Database Schema
Run:
```powershell
docker compose up -d --build
```
- On first startup, `postgres` executes `db/01_schema.sql` (tables) and `db/02_seed_mock.sql` (12 Swiss watchlist accounts + 5 `brand_guardrails` offers including `CH_EXPIRED_TEST_OFFER`).
- On every worker startup, `ensure_schema_extensions()` in `worker/app/main.py` safely runs `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` and `CREATE TABLE IF NOT EXISTS` for `oauth_tokens`, `content_recommendations` review columns, `is_published`/`published_at`/`published_by` on `content_versions`, `reminder_jobs`, and starts the background SMTP reminder scheduler thread.

### Step C: Import & Publish the 3 n8n Workflows
Open `http://localhost:5678` (or use `n8n import:workflow` + `n8n publish:workflow`):
1. `workflows/01_research_and_outliers.json`
2. `workflows/02_planning_and_guardrails.json`
3. `workflows/03_production_streams.json`
Ensure all 3 workflows are **Published / Active** so their `/webhook/*` endpoints respond to the dashboard.

---

## 3. Detailed Workflow Working (Plain-English Breakdown)

### Workflow 01: Research, Outlier Scoring (`>= 2.5x`) & 5 Recommendations
* **Triggers:** Manual Trigger, Weekly Schedule Trigger (Mon 08:00), or Webhook `POST /webhook/run-research`.
* **Nodes & Data Flow:**
  1. **Fetch Watchlist Accounts (`GET http://worker:8000/api/research/watchlist`):** Loads active Swiss Instagram & TikTok handles from `watchlist_accounts`.
  2. **Collect Watchlist Posts (`POST /api/research/collect-posts`):** Uses Apify (`apify~instagram-post-scraper` & `clockworks~tiktok-scraper`) if `APIFY_API_TOKEN` is set; otherwise uses free `yt-dlp` for TikTok + deterministic mock posts (or CSV import via `/api/research/import-posts-csv`).
  3. **Score Outliers (`POST /api/research/score-outliers`):** Computes each account's median baseline views and engagement (when `>= 3` posts exist) and sets `is_outlier = TRUE` **only** when `max(views/baseline, eng/baseline) >= 2.5`.
  4. **Generate 5 Recommendations (`POST /api/research/generate-recommendations`):** Preserves previously reviewed (`APPROVED` / `CHANGES_REQUESTED` / `REJECTED`) or calendar-linked ideas, generates 5 source-linked ideas (`static_post`, `carousel`, `ai_video`, `2x employee_video`), and logs API usage to `api_usage_logs`.
* **Dashboard Controls (Page 2 — Content Ideas):** Reviewers can Approve, Request Changes (`reviewer_feedback`), Reject, **Undo Review**, or **override the format** (`Static Post` / `Carousel` / `AI Video` / `Employee Video` via `POST /api/ideas/{id}/format`) before Stage 2 runs.

### Workflow 02: Content Calendar, Guardrail Gate & EN/FR/DE Localisation
* **Triggers:** Manual Trigger or Webhook `POST /webhook/run-planning`.
* **Nodes & Data Flow:**
  1. **Build Calendar & Validate Guardrails (`POST /api/planning/build-calendar`):**
     - Prioritizes `APPROVED` / non-rejected ideas, schedules them starting from `date.today()`, maps each idea's `production_stream` (including any format override), and links an active `brand_guardrails` offer.
     - Intentionally appends `CH_EXPIRED_TEST_OFFER` to prove the guardrail blocker catches expired dates & missing German disclaimers (`validation_status = 'BLOCKED'`).
  2. **IF: Any Items Passed Guardrails? (`passed_count > 0`):** Only continues if at least one calendar slot passed validation.
  3. **Localise PASSED Items (`POST /api/planning/localise-all`):**
     - Skips `BLOCKED` items completely.
     - Calls LLM (Gemini -> Groq fallback -> deterministic fallback) with `reviewer_feedback`, strict language purity rules, and exact `brand_guardrails` CHF prices & EN/FR/DE disclaimers.
     - `_enforce_guardrail_in_caption()` and `_enforce_guardrail_in_voiceover()` guarantee CHF prices and exact disclaimers are never altered or omitted.
     - Inserts `v1` rows into `content_versions` with `status = 'PENDING_HUMAN_APPROVAL'`.

### Workflow 03: Selective Production Streams with n8n IF Routing
* **Triggers:** Manual Trigger or Webhook `POST /webhook/run-production` (receives `{ run_stream_a, run_stream_b, run_stream_c }` from dashboard checkboxes).
* **Nodes & Data Flow:**
  1. **0. Prepare Stream Flags (Code Node):** Normalizes `run_stream_a`, `run_stream_b`, `run_stream_c` (default `true` for manual runs) so every downstream IF node can read `$('0. Prepare Stream Flags').first().json`.
  2. **IF: Run Stream A? -> `POST /api/production/render-stream-a`:** Renders 1:1 static or 3-slide 4:5 carousel PNGs in `./media/` and imports multi-layer `.pptx` designs into Canva Pro when connected.
  3. **IF: Run Stream B (AI Video)? -> `POST /api/production/render-stream-b`:** Optional (uncheck in UI to save Creatomate credits). Builds `.renderscript.json`, synthesizes localized voiceovers (`edge-tts` `de-CH`/`fr-CH`/`en-GB`, Gemini TTS, ElevenLabs, or local TTS), and renders 1080x1920 9:16 MP4 via Creatomate (`USE_CREATOMATE_CLOUD=true`) or local FFmpeg + stock B-roll.
  4. **IF: Run Stream C (Employee Video)? -> `POST /api/production/process-employee-sample`:** Crops raw employee clip (uploaded per post or sample) to 9:16, normalizes audio (`loudnorm`), transcribes via **Groq Whisper (`whisper-large-v3-turbo`)** with local `faster-whisper` fallback, exports a `.srt` caption file, and burns styled subtitles.
  5. **4. Production Summary (Code Node):** Returns summary of executed streams.

---

## 4. Approval Queue, Live Status, Media Archive & SMTP Reminders

* **Approval Queue (`v1 -> v2`):**
  - Reviewers can **Approve**, **Approve All 3 Languages**, **Undo Approval / Undo Reject** (`/api/versions/{id}/reset-review`, `/api/calendar/{id}/reset-review`), **Request Changes**, and submit **v2** (`/api/versions/{id}/revise`).
  - Revising creates `v+1` in `PENDING_HUMAN_APPROVAL`, marks `v1` as `SUPERSEDED` (`is_publishing_ready = FALSE`), and re-renders the preview media.
  - **Mark Published** (`/api/versions/{id}/mark-published`) tracks manual publishing strictly for `APPROVED` versions (returns HTTP 400 on unapproved/superseded items; `PUBLISHING_MODE` remains `PREVIEW_ONLY`).
* **Live Pipeline Status (`GET /api/pipeline/status`):** Tracks active stage and selected streams and auto-refreshes the dashboard every 2.5s while a run is active.
* **Media Archive (`GET /api/media/library`):** Indexes `.png`, `.mp4`, `.renderscript.json`, and `.srt` files as `Current Batch` vs `Archived Run` (allowing safe deletion of unreferenced archived files).
* **Live SMTP Reminders (`GET /api/reminders`, `POST /api/reminders/send`):** Captures reviewer email in the header and lets users send or schedule (`Now`, `1m`, `6h`, `12h`, `24h`) separate reminders for **Pending Approvals** and **Approved & Unpublished** items via a background scheduler thread.

---

## 5. Problems Encountered During Setup & How We Solved Them

| # | Problem Encountered | Root Cause | Solution Implemented |
|---|---|---|---|
| 1 | **Groq API returned `HTTP 403` (`error code: 1010`)** on both LLM chat and Whisper STT | Cloudflare in front of `api.groq.com` blocks Python `urllib`'s default `Python-urllib/3.12` `User-Agent` header | Added explicit `"User-Agent": "DominosSocialEngine/1.0"` header in `worker/app/llm.py` (`_post_chat_completion`) and `worker/app/production.py` (`_transcribe_with_groq_whisper`). |
| 2 | **Groq LLM returned `404 model_not_found`** for `llama-3.1-8b-instant` / `llama-3.3-70b-versatile` | The active Groq API key's model catalog uses `openai/gpt-oss-120b`, `qwen/qwen3.8-27b`, and `openai/gpt-oss-20b` | Queried `/openai/v1/models` and updated `GROQ_MODEL` default & fallback list in `llm.py` to `openai/gpt-oss-120b` -> `qwen/qwen3.8-27b` -> `openai/gpt-oss-20b` -> `llama-3.3-70b-versatile`. |
| 3 | **Gemini `gemini-2.0-flash` returned `HTTP 404`** while `gemini-2.5-flash` hit `503` load spikes | Google deprecated `gemini-2.0-flash` in favor of `gemini-3.8-flash` / `gemini-3.5-flash-lite` | Restored `gemini-3.8-flash` and `gemini-3.5-flash-lite` in `llm.py` and verified live JSON output (`gemini-3.5-flash-lite`) + automatic Groq fallback (`openai/gpt-oss-120b`). |
| 4 | **PowerShell 5.1 `Set-Content -Encoding UTF8` broke `n8n import:workflow`** (`Unexpected token '﻿'`) | Windows PowerShell 5.1 writes a UTF-8 BOM (`\ufeff`) by default, which `n8n`'s JSON parser rejects | Write workflow JSON files using `[System.Text.UTF8Encoding]::new($false)` (UTF-8 without BOM) when preparing imports via PowerShell. |
| 5 | **Docker commands failed inside restricted terminal sandbox** (`config.json: Access is denied`) | Docker Desktop named pipe / `~/.docker/config.json` requires host access outside sandbox | Run `docker compose` / `docker exec` commands with host access (`BypassSandbox: true`), and call `http://worker:8000` / `http://n8n:5678` inside Docker Compose networking. |
| 6 | **Worker `/health` returned connection closed right after container restart** | FastAPI startup runs `ensure_schema_extensions()` and `sync_swiss_watchlist_accounts()` (~8s) before Uvicorn opens port `8000` | Wait ~8–10 seconds (or poll `/health` with retry) after `docker compose up -d` or `docker restart dominos_worker`. |
| 7 | **Creatomate Free Trial renders capped at `270x480`** | Creatomate free-tier API watermarks/downscales cloud MP4s unless on a paid plan | Set `USE_CREATOMATE_CLOUD=false` by default in `.env.example` so Stream B renders crisp `1080x1920` MP4s locally via FFmpeg + `.renderscript.json`, switching to `true` when client supplies paid Creatomate plan. |
| 8 | **Canva OAuth callback rejected `localhost`** | Canva Developer Portal OAuth requires `127.0.0.1` for local loopback redirects | Configured `CANVA_REDIRECT_URI=http://127.0.0.1:8000/api/canva/callback` and persisted tokens in Postgres `oauth_tokens`. |
| 9 | **n8n `/signin` returned `Wrong username or password`** on existing Docker volume | The local `n8n_data` volume already had an owner account configured from an earlier setup | Run `docker exec dominos_n8n n8n user-management:reset` followed by `docker restart dominos_n8n` to restore the setup screen while keeping all imported workflows intact. |
