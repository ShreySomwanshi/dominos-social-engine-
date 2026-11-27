# Project: Domino's Multilingual AI Social Media Engine
## User Skill Level & Teaching Mode (CRITICAL)
- The user is a beginner to n8n, REST APIs, and webhooks.
- Whenever you build a workflow, endpoint, or config, briefly explain:
  1. What an API / Webhook / n8n node is doing in plain English.
  2. How data flows from one step to the next.
  3. How to test it locally step-by-step.
- Wait for user confirmation before running terminal commands (`Request Review` mode).

## Project Scope & Architecture
- Client & Goal: Domino's Switzerland — End-to-end Instagram & TikTok AI-assisted content engine (German, English, French).
- Current Phase: **Phase 1 — Paid Trial (40h cap, preview mode, no live publishing)**, expandable to **Phase 2 — Initial Production Release (160h)**.
- Stack:
  - Orchestration: n8n (Docker locally; client's existing n8n instance in handover/production)
  - Database: PostgreSQL (Docker locally; Supabase Pro in production)
  - Review UI: Lightweight custom approval dashboard (preview, approve/reject, revision feedback, status & version tracking)
  - Local Worker: Python FastAPI (outlier math, product/offer validation, Creatomate RenderScript JSON builder, WhisperX + FFmpeg employee video processing)
  - External APIs: Apify (IG/TikTok research), OpenAI API (insights, creative briefs & EN/FR/DE localisation), Canva Autofill API (editable carousels/static designs), Creatomate + fal.ai + ElevenLabs (AI-assisted videos).

## Strict Engineering Rules
1. Flag competitor posts only when engagement or view ratio is >= 2.5x the account's baseline.
2. Prices, promotional terms, validity dates, and disclaimers must come strictly from PostgreSQL `brand_guardrails`—never invented by LLMs; missing/expired/invalid data must block or flag production.
3. All posts default to `PENDING_HUMAN_APPROVAL`; revised content must be re-approved, and unapproved/superseded content cannot enter a publishing-ready state (no live publishing in Trial).