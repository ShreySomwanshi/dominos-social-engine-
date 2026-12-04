# Domino's Switzerland: Multilingual AI Social Media Content Engine (Paid Trial)

End-to-end **Instagram & TikTok** AI-assisted content engine supporting **German (DE), English (EN), and French (FR)** in **preview mode** (`PUBLISHING_MODE=PREVIEW_ONLY` - no live publishing during the Paid Trial).

---

## Architecture

* **Orchestration:** `n8n` (`http://localhost:5678`)
* **Database:** `PostgreSQL 16` (`localhost:5432`, 8 tables in `db/01_schema.sql`)
* **Worker & Approval Dashboard:** `Python FastAPI` + `FFmpeg` + `Pillow` (`http://localhost:8000`)
  * Custom Approval Dashboard: `http://localhost:8000/dashboard`
  * Interactive API Docs (Swagger): `http://localhost:8000/docs`
* **Exported Media & Editable Sources:** `./media/` (PNGs, 9:16 MP4s, `.renderscript.json` files)

---

## Quick Start (Local Trial Stack)

1. Copy `.env.example` to `.env` (keep `MOCK_MODE=true` until client keys arrive):
   ```powershell
   Copy-Item .env.example .env
   ```
2. Start all services:
   ```powershell
   docker compose up -d --build
   ```
3. Import the 3 workflows into **n8n** (`http://localhost:5678`):
   1. `workflows/01_research_and_outliers.json` -> Run first (10 accounts, `>= 2.5x` outlier scoring, 5 source-linked recommendations).
   2. `workflows/02_planning_and_guardrails.json` -> Run second (sample IG/TikTok calendar, guardrail blocker check, EN/FR/DE localisation).
   3. `workflows/03_production_streams.json` -> Run third (Stream A Canva/PNGs, Stream B Creatomate/AI Videos, Stream C Employee FFmpeg 9:16 video).
4. Review & approve everything on **http://localhost:8000/dashboard**:
   * **Approval Queue:** Preview PNGs/MP4s, inspect editable JSON payloads, Approve / Reject / Request Revision, and test `v1 -> v2` superseding.
   * **Trial API Cost Log:** Download the Trial Cost Report (`CSV` or `JSON`).
   * **Trial Acceptance:** Live pass/fail verification of every SOW Trial Acceptance item.

---

## Strict Engineering Guardrails

1. **Outlier Threshold:** Competitor/watchlist posts are flagged only when view or engagement ratio is **>= 2.5x** the account's baseline.
2. **Zero Hallucinated Offers:** Product names, CHF prices, promo terms, validity dates, and EN/FR/DE disclaimers come strictly from PostgreSQL `brand_guardrails`. Expired or incomplete records block rendering (`BLOCKED`).
3. **Human-in-the-Loop Gate:** All versions start as `PENDING_HUMAN_APPROVAL`. Revising a version marks the old one `SUPERSEDED` (`is_publishing_ready = FALSE`). Live publishing is disabled in Trial mode.

---

## Repository Structure

```text
.
├── .env.example
├── docker-compose.yml
├── README.md
├── db/
│   ├── 01_schema.sql
│   └── 02_seed_mock.sql
├── docs/
│   ├── CLIENT_HANDOVER_GUIDE.md
│   ├── IMPLEMENTATION_AND_SETUP_GUIDE.md
│   └── handover_exports/
│       ├── dominos_approved_pack.json
│       ├── trial_acceptance_snapshot.json
│       ├── trial_api_cost_report.csv
│       └── trial_api_cost_report.json
├── media/                  # Generated PNGs, MP4s, RenderScript JSONs
├── workflows/
│   ├── 01_research_and_outliers.json
│   ├── 02_planning_and_guardrails.json
│   └── 03_production_streams.json
└── worker/
    ├── Dockerfile
    ├── requirements.txt
    └── app/
        ├── main.py
        ├── db.py
        ├── outliers.py
        ├── research.py
        ├── validators.py
        ├── planning.py
        ├── creatomate.py
        ├── production.py
        └── templates/dashboard.html
```
