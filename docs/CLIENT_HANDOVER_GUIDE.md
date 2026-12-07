# Client Handover & Live Credentials Swap Guide (Domino's Switzerland)

This guide explains how the client can run the Paid Trial directly on their own machine **without Supabase or Cloudflare R2 subscriptions**, and how to transition from `MOCK_MODE=true` to live accounts.

## 0. Running the Trial on the Client's Own Machine (No Supabase / No Cloudflare R2 Needed)

* **Database:** Uses local **PostgreSQL 16** inside Docker (no Supabase account needed in Trial; Supabase Pro is Phase 2 only).
* **Media Storage:** Uses local `./media/` folder served by FastAPI (`http://localhost:8000/media/...`) (no Cloudflare R2 subscription needed in Trial; Cloudflare R2 is Phase 2 only).
* **How the client launches it locally:**
  1. Clone the repository and copy `.env.example` to `.env`.
  2. Run `docker compose up -d --build`.
  3. Import `workflows/01_*.json`, `02_*.json`, `03_*.json` into n8n (`http://localhost:5678`) and click **Publish** on each (or point `N8N_INTERNAL_URL` in `.env` to their existing n8n instance; for pre-trial demos `DEMO_N8N_FALLBACK=true` also runs stages cleanly if webhooks aren't active yet).
  4. Open the root URL (`/` redirects to `/dashboard`) — on a brand-new database, `AUTO_SEED_DEMO=true` automatically generates an initial demo batch in the background.

---

## 1. Required Client Inputs (Trial Proposal Section 4)

Collect the following from Domino's Switzerland before switching off mock mode:

### Tools & API Access
* `OPENAI_API_KEY` (OR client's **local 96GB/160GB GPU inference server** exposing an OpenAI-compatible `/v1/chat/completions` URL via vLLM or Ollama using `LLM_BASE_URL` + `LLM_MODEL`)
* **Note on ChatGPT / Claude / Gemini:** Consumer subscriptions (ChatGPT Plus, Claude Pro, Gemini web) do NOT include API access; use a pay-as-you-go API key or the client's local GPU server.
* `APIFY_API_TOKEN` (Apify account for public IG/TikTok scraping)
* `CANVA_CLIENT_ID`, `CANVA_CLIENT_SECRET`, `CANVA_ACCESS_TOKEN` (Canva paid plan with Autofill API eligibility confirmed)
* `CREATOMATE_API_KEY` (Creatomate Essential or Growth plan)
* `FAL_KEY` (fal.ai image/video generation credits — or local GPU ComfyUI endpoint)
* `ELEVENLABS_API_KEY` (OR `LOCAL_TTS_URL` pointing to local 96GB/160GB GPU TTS such as **F5-TTS / XTTS-v2 / CosyVoice** with Swiss German reference voice testing)
* Access to client's **hosted n8n instance**, **Google Workspace / Drive folder**, and **GitHub repository**

### Brand, Content & Governance Inputs
* Approved logos, brand hex colors, fonts, and tone-of-voice guide
* Confirmation on **Standard German vs. Swiss German**
* Product photographs and approved post examples
* **5 approved product/offer records** (prices in CHF, promo terms, `valid_from` / `valid_until`, EN/FR/DE disclaimers)
* Agreed list of **10 public social accounts** for research
* **1 sample employee-recorded video** (with commercial-use consent)
* Names & emails of marketing reviewer(s), final approver, and Phase 2 escalation contacts

---

## 2. Step-by-Step Swap from Mock Mode to Live Mode

1. **Update `.env`:**
   * Set `MOCK_MODE=false`
   * Keep `PUBLISHING_MODE=PREVIEW_ONLY` until Trial Acceptance is signed off
   * Paste all client API keys (`OPENAI_API_KEY`, `APIFY_API_TOKEN`, `CANVA_ACCESS_TOKEN`, `CREATOMATE_API_KEY`, `FAL_KEY`, `ELEVENLABS_API_KEY`)
2. **Replace Mock Database Rows:**
   * Update `watchlist_accounts` with the client's 10 approved IG/TikTok handles and baseline views/engagement.
   * Update `brand_guardrails` with the client's 5 real Swiss Domino's offers, exact CHF prices, dates, and official EN/FR/DE legal disclaimers.
3. **Swap Mock Scraping in n8n Workflow 1:**
   * In `workflows/01_research_and_outliers.json`, replace Node 2 (`Collect Posts (Mock Apify)`) with an HTTP Request node calling your Apify Instagram/TikTok Actor run dataset endpoint using `APIFY_API_TOKEN`, then map fields into `/api/research/score-outliers`.
4. **Supply Real Employee Footage for Stream C:**
   * Save the client's consented employee clip as `media/raw_employee_sample.mp4` and run Workflow 3 (`POST /api/production/process-employee-sample`) to crop it to 9:16, normalize audio (`loudnorm`), and burn captions.
5. **Restart Docker Worker:**
   ```powershell
   docker compose up -d --build worker
   ```

---

## 3. Trial Acceptance, Reminders & Handover Packaging

Before client demo / handover:
1. Run Workflows `01`, `02`, and `03` end-to-end in n8n (or via `http://localhost:8000/dashboard`).
   * On **2. Content Ideas**, review ideas, test **Undo Review**, or change any idea's **Format** (`Static Post`, `Carousel`, `AI Video`, `Employee Video`) before Step 2.
   * On **1. Posts to Review**, use the Stage 3 stream checkboxes (uncheck **Stream B: AI Video** anytime to save Creatomate credits via n8n IF routing).
   * Enter your reviewer email in the header to test **Pending Approvals** and **Approved & Unpublished** SMTP reminders (`Now / 1m / 6h / 12h / 24h`) on **5. Trial Summary & Costs**.
2. Open `http://localhost:8000/dashboard` -> **5. Trial Summary & Costs** and verify **All Checks Passed** (`all_passed: true`).
3. Download **Trial API Usage & Cost Report** (`CSV` via `/api/handover/cost-report?format=csv` and `JSON` via `/api/handover/cost-report?format=json`) plus **Approved Pack** (`/api/handover/approved-pack?download=true`).
4. Latest exported reports and handover docs are saved in `docs/handover_exports/` and `docs/IMPLEMENTATION_AND_SETUP_GUIDE.md`.
5. Export workflows from n8n (if modified), commit everything to the client's GitHub repository, and deploy workflows to the client's n8n instance.
