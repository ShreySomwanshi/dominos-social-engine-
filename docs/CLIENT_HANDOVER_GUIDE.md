# Client Handover & Live Credentials Swap Guide (Domino's Switzerland)

This guide explains how the client can run the Paid Trial directly on their own machine **without Supabase or Cloudflare R2 subscriptions**, and how to transition from `MOCK_MODE=true` to live accounts.

## 0. Running the Trial on the Client's Own Machine (No Supabase / No Cloudflare R2 Needed)

* **Database:** Uses local **PostgreSQL 16** inside Docker (no Supabase account needed in Trial; Supabase Pro is Phase 2 only).
* **Media Storage:** Uses local `./media/` folder served by FastAPI (`http://localhost:8000/media/...`) (no Cloudflare R2 subscription needed in Trial; Cloudflare R2 is Phase 2 only).
* **How the client launches it locally:**
  1. Clone the repository and copy `.env.example` to `.env`.
  2. Run `docker compose up -d --build`.
  3. Import `workflows/01_*.json`, `02_*.json`, `03_*.json` into n8n (`http://localhost:5678`) and click **Publish** on each (or point `N8N_INTERNAL_URL` in `.env` to their existing n8n instance).
  4. Open `http://localhost:8000/dashboard` to run and review everything.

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

## 3. Trial Acceptance & Cost Reporting

Before client demo / handover:
1. Run Workflows `01`, `02`, and `03` end-to-end in n8n.
2. Open `http://localhost:8000/dashboard` -> **Trial Acceptance** tab and verify **ALL TRIAL CHECKS PASSED**.
3. Open **Trial API Cost Log** tab -> click **Download CSV Report** (`trial_api_cost_report.csv`).
4. Export workflows from n8n (if modified), commit everything to the client's GitHub repository, and deploy workflows to the client's n8n instance.
