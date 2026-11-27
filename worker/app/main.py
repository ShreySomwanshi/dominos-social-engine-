import csv
import io
import json
import os
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.creatomate import RenderScriptRequest, build_creatomate_renderscript
from app.db import get_conn
from app.outliers import ScrapedPostInput, score_and_store_posts
from app.planning import BuildCalendarRequest, build_sample_calendar, localise_passed_calendar
from app.production import (
    MEDIA_DIR,
    process_employee_sample_video,
    render_stream_a_designs,
    render_stream_b_videos,
)
from app.research import collect_mock_posts_for_watchlist, generate_five_recommendations
from app.validators import GuardrailValidationRequest, validate_guardrail

app = FastAPI(
    title="Domino's Switzerland: Trial Worker & Approval Dashboard",
    version="0.1.0",
)

MEDIA_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/media", StaticFiles(directory=str(MEDIA_DIR)), name="media")

TEMPLATE_PATH = Path(__file__).parent / "templates" / "dashboard.html"


@app.on_event("startup")
def ensure_schema_extensions() -> None:
    """Safely add idea-review columns to existing Postgres volumes if not present yet."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                ALTER TABLE content_recommendations
                ADD COLUMN IF NOT EXISTS review_status VARCHAR(30) NOT NULL DEFAULT 'PENDING_REVIEW',
                ADD COLUMN IF NOT EXISTS reviewer_name VARCHAR(120),
                ADD COLUMN IF NOT EXISTS reviewer_feedback TEXT,
                ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;
                """
            )


class ReviewActionRequest(BaseModel):
    reviewer_name: str = Field(..., min_length=1)
    reviewer_email: Optional[str] = None
    action: str = Field(..., pattern="^(APPROVED|REJECTED|REVISION_REQUESTED)$")
    feedback: str = ""


class IdeaReviewRequest(BaseModel):
    reviewer_name: str = Field(..., min_length=1)
    action: str = Field(..., pattern="^(APPROVED|REJECTED|CHANGES_REQUESTED)$")
    feedback: str = ""


class ReviseVersionRequest(BaseModel):
    caption: str = Field(..., min_length=1)
    voiceover_script: Optional[str] = None


@app.get("/health")
def health() -> dict:
    """Verify worker and PostgreSQL connectivity."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 AS ok")
            cur.fetchone()
    return {
        "status": "ok",
        "mock_mode": os.getenv("MOCK_MODE", "true"),
        "publishing_mode": os.getenv("PUBLISHING_MODE", "PREVIEW_ONLY"),
    }


@app.get("/dashboard", response_class=HTMLResponse)
def approval_dashboard() -> HTMLResponse:
    """Serve the lightweight custom approval dashboard UI."""
    return HTMLResponse(content=TEMPLATE_PATH.read_text(encoding="utf-8"))


@app.get("/api/dashboard-data")
def get_dashboard_data() -> dict:
    """Return calendar items, multilingual versions, guardrails, accounts, posts, and API costs."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM content_calendar ORDER BY id DESC")
            calendar = cur.fetchall()
            cur.execute("SELECT * FROM content_versions ORDER BY calendar_id DESC, language, version_number DESC")
            versions = cur.fetchall()
            cur.execute("SELECT * FROM brand_guardrails ORDER BY id")
            guardrails = cur.fetchall()
            cur.execute("SELECT * FROM watchlist_accounts ORDER BY id")
            accounts = cur.fetchall()
            cur.execute("SELECT * FROM research_posts ORDER BY outlier_ratio DESC, id DESC LIMIT 50")
            posts = cur.fetchall()
            cur.execute("SELECT * FROM content_recommendations ORDER BY id")
            recommendations = cur.fetchall()
            cur.execute("SELECT * FROM api_usage_logs ORDER BY id DESC LIMIT 100")
            costs = cur.fetchall()
    return {
        "calendar": calendar,
        "versions": versions,
        "guardrails": guardrails,
        "accounts": accounts,
        "posts": posts,
        "recommendations": recommendations,
        "costs": costs,
    }


@app.get("/api/research/watchlist")
def api_get_watchlist() -> dict:
    """Return active watchlist accounts for scheduled scraping."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM watchlist_accounts WHERE is_active = TRUE ORDER BY id")
            accounts = cur.fetchall()
    return {"count": len(accounts), "accounts": accounts}


@app.post("/api/research/collect-mock-posts")
def api_collect_mock_posts() -> dict:
    """Simulate Apify scraping for all 10 watchlist accounts while MOCK_MODE=true."""
    posts = collect_mock_posts_for_watchlist()
    return {"collected": len(posts), "posts": posts}


@app.post("/api/research/generate-recommendations")
def api_generate_recommendations() -> dict:
    """Generate 5 source-linked recommendations from >= 2.5x flagged outlier posts."""
    return generate_five_recommendations()


@app.post("/api/ideas/{idea_id}/review")
def api_review_idea(idea_id: int, req: IdeaReviewRequest) -> dict:
    """Approve, request changes, or reject a research content idea before production."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE content_recommendations
                SET review_status = %s,
                    reviewer_name = %s,
                    reviewer_feedback = %s,
                    reviewed_at = NOW()
                WHERE id = %s
                RETURNING id, review_status, reviewer_name, reviewer_feedback, reviewed_at
                """,
                (req.action, req.reviewer_name, req.feedback, idea_id),
            )
            updated = cur.fetchone()
            if not updated:
                raise HTTPException(status_code=404, detail="Content idea not found")
    return updated


@app.post("/api/planning/build-calendar")
def api_build_calendar(req: BuildCalendarRequest = BuildCalendarRequest()) -> dict:
    """Build IG/TikTok sample content calendar from recommendations and validate guardrails."""
    return build_sample_calendar(req)


@app.post("/api/planning/localise-all")
def api_localise_all() -> dict:
    """Localise PASSED calendar items into EN, FR, and DE (skipping BLOCKED items)."""
    return localise_passed_calendar()


@app.post("/api/production/render-stream-a")
def api_render_stream_a() -> dict:
    """Stream A: Render Canva Autofill / PNG previews for PASSED ai_design items."""
    return render_stream_a_designs()


@app.post("/api/production/render-stream-b")
def api_render_stream_b() -> dict:
    """Stream B: Render Creatomate AI video previews for PASSED ai_video items."""
    return render_stream_b_videos()


@app.post("/api/production/process-employee-sample")
def api_process_employee_sample() -> dict:
    """Stream C: Process employee sample clip (9:16 crop, loudnorm, caption burn-in)."""
    return process_employee_sample_video()


@app.get("/api/handover/acceptance-status")
def api_acceptance_status() -> dict:
    """Verify all Trial Acceptance criteria dynamically against Postgres and /app/media."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM watchlist_accounts WHERE is_active = TRUE")
            accounts_count = cur.fetchone()["c"]

            cur.execute("SELECT COUNT(*) AS c FROM research_posts WHERE is_outlier = TRUE")
            outliers_count = cur.fetchone()["c"]

            cur.execute("SELECT COUNT(*) AS c FROM content_recommendations")
            recs_count = cur.fetchone()["c"]

            cur.execute("SELECT COUNT(*) AS c FROM brand_guardrails")
            guardrails_count = cur.fetchone()["c"]

            cur.execute("SELECT COUNT(*) AS c FROM content_calendar WHERE validation_status = 'BLOCKED'")
            blocked_count = cur.fetchone()["c"]

            cur.execute("SELECT COUNT(DISTINCT language) AS c FROM content_versions")
            langs_count = cur.fetchone()["c"]

            cur.execute("SELECT COUNT(*) AS c FROM content_versions WHERE preview_media_url IS NOT NULL")
            rendered_count = cur.fetchone()["c"]

            cur.execute(
                "SELECT COUNT(*) AS c FROM content_versions "
                "WHERE status != 'APPROVED' AND is_publishing_ready = TRUE"
            )
            unsafe_ready = cur.fetchone()["c"]

            cur.execute("SELECT COUNT(*) AS c, COALESCE(SUM(estimated_cost_usd), 0) AS total FROM api_usage_logs")
            cost_row = cur.fetchone()

    media_files = sorted(p.name for p in MEDIA_DIR.glob("*") if p.is_file())
    checks = [
        {"criterion": "10 approved watchlist accounts configured", "passed": accounts_count >= 10, "detail": f"{accounts_count} accounts"},
        {"criterion": "Outlier scoring >= 2.5x baseline executed", "passed": outliers_count >= 1, "detail": f"{outliers_count} flagged outliers"},
        {"criterion": "5 source-linked recommendations delivered", "passed": recs_count >= 5, "detail": f"{recs_count} recommendations"},
        {"criterion": "5 brand_guardrails records & invalid offer blocked", "passed": guardrails_count >= 5 and blocked_count >= 1, "detail": f"{guardrails_count} offers, {blocked_count} blocked"},
        {"criterion": "All 3 languages (DE, EN, FR) represented", "passed": langs_count == 3, "detail": f"{langs_count} / 3 languages"},
        {"criterion": "Rendered PNG/MP4 exports + editable sources generated", "passed": rendered_count >= 3 and len(media_files) >= 3, "detail": f"{rendered_count} DB previews, {len(media_files)} media files"},
        {"criterion": "Unapproved/superseded content locked from publishing", "passed": unsafe_ready == 0 and os.getenv("PUBLISHING_MODE", "PREVIEW_ONLY") == "PREVIEW_ONLY", "detail": f"unsafe_ready={unsafe_ready}, mode={os.getenv('PUBLISHING_MODE', 'PREVIEW_ONLY')}"},
        {"criterion": "Trial API usage and cost log recorded", "passed": cost_row["c"] >= 1, "detail": f"{cost_row['c']} events (${float(cost_row['total']):.4f})"},
    ]
    return {
        "all_passed": all(c["passed"] for c in checks),
        "checks": checks,
        "media_files": media_files,
    }


@app.get("/api/handover/cost-report")
def api_cost_report(format: str = "json"):
    """Export Trial API usage and cost log as JSON or downloadable CSV."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT service_name, operation, is_mock,
                       COUNT(*) AS calls,
                       SUM(units_used) AS total_units,
                       SUM(estimated_cost_usd) AS total_cost_usd
                FROM api_usage_logs
                GROUP BY service_name, operation, is_mock
                ORDER BY service_name, operation
                """
            )
            summary = cur.fetchall()
            cur.execute("SELECT * FROM api_usage_logs ORDER BY id DESC")
            events = cur.fetchall()

    if format.lower() == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["id", "service_name", "operation", "is_mock", "units_used", "estimated_cost_usd", "created_at"])
        for ev in events:
            writer.writerow([
                ev["id"], ev["service_name"], ev["operation"], ev["is_mock"],
                ev["units_used"], ev["estimated_cost_usd"], ev["created_at"].isoformat(),
            ])
        return Response(
            content=buf.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=trial_api_cost_report.csv"},
        )

    total_usd = sum(float(r["total_cost_usd"] or 0) for r in summary)
    return {"total_estimated_cost_usd": round(total_usd, 4), "summary": summary, "events": events}


def _call_n8n_webhook(path: str) -> dict:
    """Trigger an active n8n workflow webhook inside the Docker network."""
    n8n_base = os.getenv("N8N_INTERNAL_URL", "http://n8n:5678")
    url = f"{n8n_base}/webhook/{path}"
    req = urllib.request.Request(url, data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read().decode("utf-8") or "{}"
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise HTTPException(
                status_code=400,
                detail=f"Workflow webhook '/webhook/{path}' is not Active in n8n yet. Open http://localhost:5678 and turn on the Active toggle for this workflow.",
            ) from exc
        raise HTTPException(status_code=502, detail=f"n8n returned HTTP {exc.code}") from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach n8n: {exc}") from exc


@app.post("/api/pipeline/trigger/{step}")
def api_trigger_n8n_step(step: str) -> dict:
    """Trigger n8n workflows directly from the Approval Dashboard."""
    webhook_map = {
        "research": ["run-research"],
        "planning": ["run-planning"],
        "production": ["run-production"],
        "all": ["run-research", "run-planning", "run-production"],
    }
    paths = webhook_map.get(step)
    if not paths:
        raise HTTPException(status_code=404, detail="Unknown pipeline step")
    results = {p: _call_n8n_webhook(p) for p in paths}
    return {"triggered": paths, "results": results}


@app.post("/api/research/score-outliers")
def api_score_outliers(posts: list[ScrapedPostInput]) -> dict:
    """Score scraped IG/TikTok posts and flag outliers >= 2.5x account baseline."""
    scored = score_and_store_posts(posts)
    flagged = [p for p in scored if p["is_outlier"]]
    return {"processed": len(scored), "outliers_flagged": len(flagged), "posts": scored}


@app.post("/api/guardrails/validate")
def api_validate_guardrail(req: GuardrailValidationRequest):
    """Validate offer price, dates, terms, and EN/FR/DE disclaimers before production."""
    return validate_guardrail(req)


@app.post("/api/video/renderscript")
def api_build_renderscript(req: RenderScriptRequest) -> dict:
    """Generate an editable Creatomate RenderScript JSON payload."""
    return {"renderscript": build_creatomate_renderscript(req)}


@app.post("/api/versions/{version_id}/review")
def api_review_version(version_id: int, req: ReviewActionRequest) -> dict:
    """Apply human approval, rejection, or revision request and log the audit trail."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, status FROM content_versions WHERE id = %s", (version_id,))
            version = cur.fetchone()
            if not version:
                raise HTTPException(status_code=404, detail="Content version not found")
            if version["status"] == "SUPERSEDED":
                raise HTTPException(status_code=400, detail="Superseded versions cannot be reviewed")

            cur.execute(
                "UPDATE content_versions SET status = %s WHERE id = %s RETURNING id, status, is_publishing_ready",
                (req.action, version_id),
            )
            updated = cur.fetchone()
            cur.execute(
                """
                INSERT INTO approval_logs (content_version_id, reviewer_name, reviewer_email, action, feedback)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (version_id, req.reviewer_name, req.reviewer_email, req.action, req.feedback),
            )
    return updated


@app.post("/api/versions/{version_id}/revise")
def api_revise_version(version_id: int, req: ReviseVersionRequest) -> dict:
    """Supersede the old version and create v+1 in PENDING_HUMAN_APPROVAL."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM content_versions WHERE id = %s", (version_id,))
            old = cur.fetchone()
            if not old:
                raise HTTPException(status_code=404, detail="Content version not found")

            cur.execute("UPDATE content_versions SET status = 'SUPERSEDED' WHERE id = %s", (version_id,))
            cur.execute(
                """
                INSERT INTO content_versions (
                    calendar_id, language, version_number, caption, on_screen_text,
                    voiceover_script, editable_source_type, editable_source_ref,
                    editable_payload_json, preview_media_url, status
                )
                VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s::jsonb, %s, 'PENDING_HUMAN_APPROVAL')
                RETURNING id, version_number, status, is_publishing_ready
                """,
                (
                    old["calendar_id"],
                    old["language"],
                    old["version_number"] + 1,
                    req.caption,
                    json.dumps(old["on_screen_text"] or []),
                    req.voiceover_script if req.voiceover_script is not None else old["voiceover_script"],
                    old["editable_source_type"],
                    old["editable_source_ref"],
                    json.dumps(old["editable_payload_json"]) if old["editable_payload_json"] else None,
                    old["preview_media_url"],
                ),
            )
            created = cur.fetchone()
    return {"superseded_version_id": version_id, "new_version": created}


@app.post("/api/demo/seed-review-item")
def api_seed_demo_review_item() -> dict:
    """Seed one valid EN/FR/DE AI video item and one blocked expired-offer item for dashboard testing."""
    valid_check = validate_guardrail(
        GuardrailValidationRequest(product_code="CH_MEAL_DUO_2026", planned_date=date(2026, 12, 1))
    )
    blocked_check = validate_guardrail(
        GuardrailValidationRequest(product_code="CH_EXPIRED_TEST_OFFER", planned_date=date(2026, 12, 1))
    )

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO content_calendar (
                    guardrail_id, campaign_name, platform, format, production_stream,
                    planned_date, master_language, validation_status, validation_errors
                )
                VALUES (%s, %s, 'tiktok', 'tiktok_video', 'ai_video', '2026-12-01', 'en', %s, %s::jsonb)
                RETURNING id
                """,
                (
                    valid_check.guardrail["id"],
                    "Swiss Duo Deal: Winter Launch (Demo)",
                    valid_check.status,
                    json.dumps(valid_check.errors),
                ),
            )
            valid_cal_id = cur.fetchone()["id"]

            localized = [
                ("en", "Two medium pizzas + 1 side for CHF 29.90. Order online tonight!", "Hot Swiss Duo Deal!", "CHF 29.90", valid_check.guardrail["disclaimer_en"]),
                ("fr", "Deux pizzas moyennes + 1 accompagnement pour CHF 29.90. Commandez en ligne ce soir !", "Offre Duo Suisse !", "CHF 29.90", valid_check.guardrail["disclaimer_fr"]),
                ("de", "Zwei mittlere Pizzen + 1 Beilage für CHF 29.90. Jetzt online bestellen!", "Schweizer Duo-Deal!", "CHF 29.90", valid_check.guardrail["disclaimer_de"]),
            ]
            for lang, caption, hook, price, disc in localized:
                rs = build_creatomate_renderscript(
                    RenderScriptRequest(
                        language=lang,
                        hook_text=hook,
                        offer_headline=valid_check.guardrail["product_name"],
                        price_label=price,
                        disclaimer_text=disc,
                    )
                )
                cur.execute(
                    """
                    INSERT INTO content_versions (
                        calendar_id, language, version_number, caption,
                        voiceover_script, editable_source_type, editable_source_ref,
                        editable_payload_json, status
                    )
                    VALUES (%s, %s, 1, %s, %s, 'CREATOMATE_RENDERSCRIPT', %s, %s::jsonb, 'PENDING_HUMAN_APPROVAL')
                    """,
                    (valid_cal_id, lang, caption, caption, f"creatomate://demo-duo-{lang}", json.dumps(rs)),
                )

            cur.execute(
                """
                INSERT INTO content_calendar (
                    guardrail_id, campaign_name, platform, format, production_stream,
                    planned_date, master_language, validation_status, validation_errors
                )
                VALUES (%s, %s, 'instagram', 'carousel', 'ai_design', '2026-12-01', 'en', %s, %s::jsonb)
                """,
                (
                    blocked_check.guardrail["id"],
                    "Blocked Expired Offer Test",
                    blocked_check.status,
                    json.dumps(blocked_check.errors),
                ),
            )

            cur.execute(
                """
                INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd)
                VALUES ('openai', 'demo_localisation_en_fr_de', TRUE, 1200, 0.0000)
                """
            )

    return {"seeded_valid_calendar_id": valid_cal_id, "blocked_errors": blocked_check.errors}
