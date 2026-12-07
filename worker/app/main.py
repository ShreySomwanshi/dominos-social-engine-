import csv
import io
import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional
from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.canva import (
    build_authorize_url,
    exchange_code_for_tokens,
    get_granted_scopes,
    get_valid_access_token,
    list_brand_templates,
)
from app.creatomate import RenderScriptRequest, build_creatomate_renderscript
from app.db import get_conn
from app.outliers import ScrapedPostInput, score_and_store_posts
from app.planning import BuildCalendarRequest, build_sample_calendar, localise_passed_calendar
from app.production import (
    DEFAULT_YOUTUBE_SAMPLE,
    MEDIA_DIR,
    fetch_youtube_employee_sample,
    process_employee_sample_video,
    render_single_version_media,
    render_stream_a_designs,
    render_stream_b_videos,
    save_uploaded_employee_video,
)
from app.reminders import (
    is_smtp_configured,
    schedule_or_send_reminder,
    start_reminder_scheduler,
)
from app.research import (
    collect_mock_posts_for_watchlist,
    collect_posts_for_watchlist,
    generate_five_recommendations,
    import_watchlist_posts_from_csv,
    sync_swiss_watchlist_accounts,
)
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
            cur.execute(
                """
                ALTER TABLE approval_logs DROP CONSTRAINT IF EXISTS approval_logs_action_check;
                ALTER TABLE approval_logs ADD CONSTRAINT approval_logs_action_check
                    CHECK (action IN ('APPROVED', 'REJECTED', 'REVISION_REQUESTED', 'UNDO_TO_PENDING'));
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS oauth_tokens (
                    provider        VARCHAR(50) PRIMARY KEY,
                    access_token    TEXT NOT NULL,
                    refresh_token   TEXT,
                    scope           TEXT,
                    expires_at      DOUBLE PRECISION DEFAULT 0,
                    raw_json        JSONB DEFAULT '{}'::jsonb,
                    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute(
                """
                ALTER TABLE content_versions
                ADD COLUMN IF NOT EXISTS is_published BOOLEAN NOT NULL DEFAULT FALSE,
                ADD COLUMN IF NOT EXISTS published_at TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS published_by VARCHAR(120);
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS reminder_jobs (
                    id                  SERIAL PRIMARY KEY,
                    recipient_email     VARCHAR(200) NOT NULL,
                    reminder_type       VARCHAR(50) NOT NULL CHECK (reminder_type IN ('PENDING_APPROVALS', 'APPROVED_UNPUBLISHED')),
                    delay_label         VARCHAR(20) NOT NULL,
                    scheduled_for       TIMESTAMPTZ NOT NULL,
                    status              VARCHAR(30) NOT NULL DEFAULT 'SCHEDULED'
                                        CHECK (status IN ('SCHEDULED', 'SENT', 'FAILED', 'SKIPPED_EMPTY')),
                    items_count         INTEGER NOT NULL DEFAULT 0,
                    error_message       TEXT,
                    sent_at             TIMESTAMPTZ,
                    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
    sync_swiss_watchlist_accounts()
    start_reminder_scheduler()
    _maybe_start_demo_bootstrap()


class ReviewActionRequest(BaseModel):
    reviewer_name: str = Field(..., min_length=1)
    reviewer_email: Optional[str] = None
    action: str = Field(..., pattern="^(APPROVED|REJECTED|REVISION_REQUESTED)$")
    feedback: str = ""


class UndoReviewRequest(BaseModel):
    reviewer_name: str = Field(default="Marketing Reviewer", min_length=1)
    feedback: str = "Reviewer undid previous decision"


class IdeaReviewRequest(BaseModel):
    reviewer_name: str = Field(..., min_length=1)
    action: str = Field(..., pattern="^(PENDING_REVIEW|APPROVED|REJECTED|CHANGES_REQUESTED)$")
    feedback: str = ""


class IdeaFormatRequest(BaseModel):
    production_stream: str = Field(..., pattern="^(static_post|carousel|ai_video|employee_video)$")


class PipelineTriggerRequest(BaseModel):
    run_stream_a: bool = True
    run_stream_b: bool = True
    run_stream_c: bool = True


class MarkPublishedRequest(BaseModel):
    published_by: str = Field(default="Marketing Reviewer", min_length=1)
    published: bool = True


class SendReminderRequest(BaseModel):
    recipient_email: str = Field(..., min_length=3)
    reminder_type: str = Field(..., pattern="^(PENDING_APPROVALS|APPROVED_UNPUBLISHED)$")
    delay: str = Field(default="now", pattern="^(now|1m|6h|12h|24h)$")


class ReviseVersionRequest(BaseModel):
    caption: str = Field(..., min_length=1)
    voiceover_script: Optional[str] = None
    headline: Optional[str] = None
    rerender_media: bool = True


class RescheduleRequest(BaseModel):
    planned_date: date


class GuardrailCreateRequest(BaseModel):
    product_code: str = Field(..., min_length=2, max_length=50)
    product_name: str = Field(..., min_length=2, max_length=150)
    price_chf: Optional[float] = None
    promo_terms: Optional[str] = ""
    valid_from: Optional[date] = None
    valid_until: Optional[date] = None
    disclaimer_en: Optional[str] = ""
    disclaimer_fr: Optional[str] = ""
    disclaimer_de: Optional[str] = ""
    is_active: bool = True


class GuardrailUpdateRequest(BaseModel):
    product_name: Optional[str] = Field(None, min_length=2, max_length=150)
    price_chf: Optional[float] = None
    promo_terms: Optional[str] = None
    valid_from: Optional[date] = None
    valid_until: Optional[date] = None
    disclaimer_en: Optional[str] = None
    disclaimer_fr: Optional[str] = None
    disclaimer_de: Optional[str] = None
    is_active: Optional[bool] = None


@app.get("/", include_in_schema=False)
def root_redirect() -> RedirectResponse:
    """Redirect bare domain/subdomain root directly to the Content Review Portal."""
    return RedirectResponse(url="/dashboard")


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
    """Return calendar items, multilingual versions, guardrails, accounts, posts, audit logs, platform breakdown, and API costs."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cc.*,
                       bg.product_code, bg.product_name, bg.price_chf, bg.valid_from, bg.valid_until,
                       cr.source_url,
                       rp.outlier_ratio AS source_outlier_ratio,
                       wa.handle AS source_handle,
                       wa.platform AS source_platform
                FROM content_calendar cc
                LEFT JOIN brand_guardrails bg ON bg.id = cc.guardrail_id
                LEFT JOIN content_recommendations cr ON cr.id = cc.recommendation_id
                LEFT JOIN research_posts rp ON rp.id = cr.source_post_id
                LEFT JOIN watchlist_accounts wa ON wa.id = rp.account_id
                ORDER BY cc.id ASC
                """
            )
            calendar = cur.fetchall()
            cur.execute("SELECT * FROM content_versions ORDER BY calendar_id ASC, language, version_number DESC")
            versions = cur.fetchall()
            cur.execute("SELECT * FROM brand_guardrails ORDER BY id")
            guardrails = cur.fetchall()
            cur.execute("SELECT * FROM watchlist_accounts ORDER BY id")
            accounts = cur.fetchall()
            cur.execute("SELECT * FROM research_posts ORDER BY outlier_ratio DESC, id DESC LIMIT 50")
            posts = cur.fetchall()
            cur.execute(
                """
                SELECT cr.*,
                       rp.outlier_ratio AS source_outlier_ratio,
                       wa.handle AS source_handle,
                       wa.platform AS source_platform
                FROM content_recommendations cr
                LEFT JOIN research_posts rp ON rp.id = cr.source_post_id
                LEFT JOIN watchlist_accounts wa ON wa.id = rp.account_id
                ORDER BY cr.id DESC
                """
            )
            recommendations = cur.fetchall()
            cur.execute("SELECT * FROM api_usage_logs ORDER BY id DESC LIMIT 100")
            costs = cur.fetchall()
            cur.execute(
                """
                SELECT al.*,
                       cv.calendar_id, cv.language, cv.version_number,
                       cc.campaign_name
                FROM approval_logs al
                JOIN content_versions cv ON cv.id = al.content_version_id
                JOIN content_calendar cc ON cc.id = cv.calendar_id
                ORDER BY al.id DESC
                LIMIT 60
                """
            )
            audit_logs = cur.fetchall()
            cur.execute(
                """
                SELECT wa.platform,
                       COUNT(DISTINCT wa.id) AS accounts_count,
                       COUNT(rp.id) AS posts_count,
                       COALESCE(SUM(CASE WHEN rp.is_outlier THEN 1 ELSE 0 END), 0) AS outliers_count,
                       MAX(rp.collected_at) AS last_collected_at
                FROM watchlist_accounts wa
                LEFT JOIN research_posts rp ON rp.account_id = wa.id
                WHERE wa.is_active = TRUE
                GROUP BY wa.platform
                ORDER BY wa.platform
                """
            )
            platform_breakdown = cur.fetchall()
            cur.execute(
                """
                SELECT
                    MAX(created_at) FILTER (WHERE operation IN ('generate_5_recommendations', 'live_watchlist_scrape_ig_tiktok', 'watchlist_scrape_10_accounts', 'free_tiktok_watchlist_scrape', 'manual_csv_research_import')) AS research_last_run,
                    MAX(created_at) FILTER (WHERE operation = 'localise_calendar_en_fr_de') AS planning_last_run,
                    MAX(created_at) FILTER (WHERE operation IN ('stream_a_carousel_static_render', 'stream_b_renderscript_mp4', 'stream_c_speech_to_text', 'v2_revision_media_rerender')) AS production_last_run
                FROM api_usage_logs
                """
            )
            last_runs = cur.fetchone() or {}
    return {
        "calendar": calendar,
        "versions": versions,
        "guardrails": guardrails,
        "accounts": accounts,
        "posts": posts,
        "recommendations": recommendations,
        "costs": costs,
        "audit_logs": audit_logs,
        "platform_breakdown": platform_breakdown,
        "last_runs": last_runs,
    }


@app.get("/api/research/watchlist")
def api_get_watchlist() -> dict:
    """Return active watchlist accounts for scheduled scraping."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM watchlist_accounts WHERE is_active = TRUE ORDER BY id")
            accounts = cur.fetchall()
    return {"count": len(accounts), "accounts": accounts}


@app.post("/api/research/collect-posts")
@app.post("/api/research/collect-mock-posts")
def api_collect_posts() -> dict:
    """Scrape active IG/TikTok accounts via Apify when APIFY_API_TOKEN is set, else mock."""
    posts = collect_posts_for_watchlist()
    return {"collected": len(posts), "posts": posts}


@app.post("/api/research/generate-recommendations")
def api_generate_recommendations() -> dict:
    """Generate 5 source-linked recommendations from >= 2.5x flagged outlier posts."""
    return generate_five_recommendations()


@app.get("/api/research/sample-csv")
def api_research_sample_csv():
    """Download a sample CSV template for free manual IG/TikTok watchlist research import."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["platform", "handle", "post_url", "format", "caption", "views_count", "likes_count", "comments_count", "shares_count"])
    writer.writerow(["instagram", "diecipizza", "https://www.instagram.com/diecipizza/p/sample1/", "reel", "Wood-fired crispy dough baseline", 8200, 310, 18, 9])
    writer.writerow(["instagram", "diecipizza", "https://www.instagram.com/diecipizza/p/sample2/", "static", "Margherita lunchtime special", 7900, 290, 14, 6])
    writer.writerow(["instagram", "diecipizza", "https://www.instagram.com/diecipizza/p/sample3/", "carousel", "5 Zurich toppings customers love", 8500, 340, 22, 15])
    writer.writerow(["instagram", "diecipizza", "https://www.instagram.com/diecipizza/p/sample_outlier/", "reel", "Molten Swiss cheese pull slow-mo!", 34000, 1850, 95, 140])
    writer.writerow(["tiktok", "justeat_switzerland", "https://www.tiktok.com/@justeat_switzerland/video/1", "tiktok_video", "Friday delivery rush", 12000, 420, 21, 12])
    writer.writerow(["tiktok", "justeat_switzerland", "https://www.tiktok.com/@justeat_switzerland/video/2", "tiktok_video", "Lunch box check", 11500, 390, 19, 10])
    writer.writerow(["tiktok", "justeat_switzerland", "https://www.tiktok.com/@justeat_switzerland/video/3", "tiktok_video", "Weekend combo unboxing", 12400, 440, 24, 14])
    writer.writerow(["tiktok", "justeat_switzerland", "https://www.tiktok.com/@justeat_switzerland/video/4", "tiktok_video", "POV: pizza arrives in 18 mins", 49000, 2900, 160, 310])
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=sample_watchlist_posts.csv"},
    )


@app.post("/api/research/import-posts-csv")
async def api_import_posts_csv(
    file: Optional[UploadFile] = File(None),
    csv_text: Optional[str] = Form(None),
    regenerate_ideas: bool = Form(True),
) -> dict:
    """Import IG/TikTok watchlist posts from CSV (free Apify alternative), score >=2.5x outliers, and optionally refresh 5 ideas."""
    raw_text = csv_text or ""
    if file is not None:
        raw_bytes = await file.read()
        raw_text = raw_bytes.decode("utf-8-sig", errors="replace")
    if not raw_text.strip():
        raise HTTPException(status_code=400, detail="Please upload a CSV file or provide csv_text.")

    try:
        res = await run_in_threadpool(import_watchlist_posts_from_csv, raw_text)
        if regenerate_ideas and res["outliers_flagged"] > 0:
            res["recommendations"] = await run_in_threadpool(generate_five_recommendations)
        return res
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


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


@app.post("/api/ideas/{idea_id}/format")
def api_override_idea_format(idea_id: int, req: IdeaFormatRequest) -> dict:
    """Override an idea's production format (Static / Carousel / AI Video / Employee Video) before Stage 2 planning."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE content_recommendations
                SET production_stream = %s
                WHERE id = %s
                RETURNING id, production_stream, intended_platform, hook, review_status
                """,
                (req.production_stream, idea_id),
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


class FetchYoutubeRequest(BaseModel):
    youtube_url: str = DEFAULT_YOUTUBE_SAMPLE


@app.post("/api/production/fetch-employee-sample")
def api_fetch_employee_sample(req: FetchYoutubeRequest = FetchYoutubeRequest()) -> dict:
    """Download first 12s of a YouTube video as Stream C sample footage."""
    try:
        return fetch_youtube_employee_sample(req.youtube_url)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/production/upload-employee-video")
async def api_upload_employee_video(
    file: UploadFile = File(...),
    reprocess: bool = Form(True),
    calendar_id: Optional[int] = Form(None),
) -> dict:
    """Upload a raw store-team video clip (globally or for one calendar_id), transcribe via Whisper, and render Stream C previews."""
    try:
        content = await file.read()
        upload_info = await run_in_threadpool(save_uploaded_employee_video, file.filename or "upload.mp4", content, calendar_id)
        result = {"upload": upload_info}
        if reprocess:
            result["stream_c"] = await run_in_threadpool(process_employee_sample_video, calendar_id)
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/canva/login")
def api_canva_login(assets: int = 0):
    """Redirect the user to Canva OAuth consent page to connect their Canva Pro account."""
    try:
        return RedirectResponse(url=build_authorize_url(include_assets=bool(assets)))
    except Exception as exc:
        return RedirectResponse(url="/dashboard?canva_error=" + urllib.parse.quote(str(exc)))


@app.get("/api/canva/callback")
def api_canva_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
):
    """Handle Canva OAuth callback, save tokens, or surface OAuth errors cleanly."""
    if error or not code:
        detail = error_description or "Canva did not return an authorization code. Check Canva app scopes and redirect URL."
        msg = f"{error}: {detail}" if error else detail
        return RedirectResponse(url="/dashboard?canva_error=" + urllib.parse.quote(msg))
    if not state:
        return RedirectResponse(
            url="/dashboard?canva_error=" + urllib.parse.quote("Missing OAuth state parameter.")
        )
    try:
        exchange_code_for_tokens(code, state)
    except Exception as exc:
        return RedirectResponse(url="/dashboard?canva_error=" + urllib.parse.quote(str(exc)))
    return RedirectResponse(url="/dashboard?canva_connected=1")


@app.get("/api/canva/status")
def api_canva_status() -> dict:
    """Check whether Canva OAuth is connected, granted scopes, and available Brand Templates."""
    token = get_valid_access_token()
    if not token:
        return {"connected": False, "has_asset_write": False, "scopes": [], "brand_templates": []}
    scopes = get_granted_scopes()
    has_asset_write = "asset:write" in scopes
    try:
        templates = list_brand_templates(token)
        return {"connected": True, "has_asset_write": has_asset_write, "scopes": scopes, "brand_templates": templates}
    except Exception as exc:
        return {"connected": True, "has_asset_write": has_asset_write, "scopes": scopes, "brand_templates": [], "note": str(exc)}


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
        writer.writerow(["id", "service_name", "operation", "is_mock", "units_used", "estimated_cost_usd", "metadata", "created_at"])
        for ev in events:
            writer.writerow([
                ev["id"], ev["service_name"], ev["operation"], ev["is_mock"],
                ev["units_used"], ev["estimated_cost_usd"], json.dumps(ev.get("metadata") or {}), ev["created_at"].isoformat(),
            ])
        return Response(
            content=buf.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=trial_api_cost_report.csv"},
        )

    total_usd = sum(float(r["total_cost_usd"] or 0) for r in summary)
    return {"total_estimated_cost_usd": round(total_usd, 4), "summary": summary, "events": events}


@app.get("/api/handover/approved-pack")
def api_approved_pack(download: bool = False):
    """Export all APPROVED active versions (publishing_mode remains PREVIEW_ONLY during Trial)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cv.id AS version_id, cv.calendar_id, cc.campaign_name, cc.platform, cc.format,
                       cc.production_stream, cc.planned_date, bg.product_code, bg.product_name, bg.price_chf,
                       cv.language, cv.version_number, cv.caption, cv.on_screen_text, cv.voiceover_script,
                       cv.editable_source_type, cv.editable_source_ref, cv.preview_media_url,
                       cv.status, cv.is_publishing_ready
                FROM content_versions cv
                JOIN content_calendar cc ON cc.id = cv.calendar_id
                LEFT JOIN brand_guardrails bg ON bg.id = cc.guardrail_id
                WHERE cv.status = 'APPROVED'
                  AND cv.is_publishing_ready = TRUE
                  AND cc.validation_status = 'PASSED'
                ORDER BY cc.planned_date ASC, cc.id ASC, cv.language ASC
                """
            )
            items = cur.fetchall()

    pack = {
        "publishing_mode": os.getenv("PUBLISHING_MODE", "PREVIEW_ONLY"),
        "approved_count": len(items),
        "items": [
            {
                **it,
                "planned_date": str(it["planned_date"]) if it.get("planned_date") else None,
                "price_chf": float(it["price_chf"]) if it.get("price_chf") is not None else None,
            }
            for it in items
        ],
    }
    if download:
        return Response(
            content=json.dumps(pack, indent=2, default=str),
            media_type="application/json",
            headers={"Content-Disposition": "attachment; filename=dominos_approved_pack.json"},
        )
    return pack


@app.get("/api/media/library")
def api_media_library() -> dict:
    """List all generated PNGs, MP4s, and RenderScript JSONs on disk, tagged as Current Batch vs Archived."""
    active_refs: dict[str, dict] = {}
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cv.id, cv.calendar_id, cv.language, cv.version_number, cv.status,
                       cv.preview_media_url, cv.editable_payload_json, cc.campaign_name
                FROM content_versions cv
                JOIN content_calendar cc ON cc.id = cv.calendar_id
                WHERE cv.status != 'SUPERSEDED'
                """
            )
            for row in cur.fetchall():
                meta = {
                    "version_id": row["id"],
                    "calendar_id": row["calendar_id"],
                    "campaign_name": row["campaign_name"],
                    "language": row["language"],
                    "version_number": row["version_number"],
                    "status": row["status"],
                }
                pm = row.get("preview_media_url")
                if pm:
                    active_refs[pm] = meta
                    if pm.endswith(".mp4"):
                        rs_url = pm[:-4] + ".renderscript.json"
                        active_refs[rs_url] = meta
                payload = row.get("editable_payload_json") or {}
                for slide_url in (payload.get("carousel_slides") or []):
                    if isinstance(slide_url, str):
                        active_refs[slide_url] = meta

    files: list[dict] = []
    if MEDIA_DIR.exists():
        for p in MEDIA_DIR.iterdir():
            if not p.is_file() or p.name.startswith(".") or "_upload_tmp" in p.name:
                continue
            low = p.name.lower()
            if low.endswith(".png") or low.endswith(".jpg") or low.endswith(".jpeg"):
                kind = "image"
            elif low.endswith(".mp4"):
                kind = "video"
            elif low.endswith(".renderscript.json"):
                kind = "renderscript"
            elif low.endswith(".srt"):
                kind = "captions"
            else:
                continue

            url = f"/media/{p.name}"
            stat = p.stat()
            ref = active_refs.get(url)
            m = re.search(r"cal(\d+)_(de|en|fr)_v(\d+)", p.name)
            if p.name.startswith("stream_a_"):
                stream_label = "Stream A (Design)"
            elif p.name.startswith("stream_b_"):
                stream_label = "Stream B (AI Video)"
            elif p.name.startswith("stream_c_"):
                stream_label = "Stream C (Store Video)"
            elif p.name.startswith("raw_employee_"):
                stream_label = "Store Raw Clip"
            else:
                stream_label = "Media Asset"

            files.append(
                {
                    "filename": p.name,
                    "url": url,
                    "kind": kind,
                    "stream": stream_label,
                    "calendar_id": int(m.group(1)) if m else (ref["calendar_id"] if ref else None),
                    "language": m.group(2) if m else (ref["language"] if ref else None),
                    "version_number": int(m.group(3)) if m else (ref["version_number"] if ref else None),
                    "in_current_batch": ref is not None,
                    "campaign_name": ref["campaign_name"] if ref else None,
                    "version_status": ref["status"] if ref else "ARCHIVED_RUN",
                    "size_kb": round(stat.st_size / 1024.0, 1),
                    "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                    "_mtime": stat.st_mtime,
                }
            )

    files.sort(key=lambda f: f["_mtime"], reverse=True)
    for f in files:
        f.pop("_mtime", None)

    active_count = sum(1 for f in files if f["in_current_batch"])
    return {
        "total_files": len(files),
        "active_count": active_count,
        "archived_count": len(files) - active_count,
        "files": files,
    }


@app.delete("/api/media/archive/{filename}")
def api_delete_archived_media(filename: str) -> dict:
    """Safely delete an unreferenced archived media file from /app/media."""
    if not filename or Path(filename).name != filename or filename.startswith("."):
        raise HTTPException(status_code=400, detail="Invalid filename")
    target = MEDIA_DIR / filename
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Media file not found")

    lib = api_media_library()
    match = next((f for f in lib["files"] if f["filename"] == filename), None)
    if match and match["in_current_batch"]:
        raise HTTPException(status_code=400, detail="Cannot delete media that belongs to the current active batch.")

    target.unlink()
    return {"deleted": filename}


_PIPELINE_LOCK = threading.Lock()
_PIPELINE_STATUS: dict = {
    "running": False,
    "step": None,
    "active_stage": None,
    "message": "Idle",
    "selected_streams": {"run_stream_a": True, "run_stream_b": True, "run_stream_c": True},
    "started_at": None,
    "updated_at": None,
    "finished_at": None,
    "last_error": None,
}


def _set_pipeline_status(**updates) -> None:
    with _PIPELINE_LOCK:
        _PIPELINE_STATUS.update(updates)
        _PIPELINE_STATUS["updated_at"] = datetime.now(timezone.utc).isoformat()


@app.get("/api/pipeline/status")
def api_pipeline_status() -> dict:
    """Return live execution state for dashboard auto-refresh and multi-tab sync."""
    with _PIPELINE_LOCK:
        return dict(_PIPELINE_STATUS)


def _run_direct_stage_fallback(path: str, payload: dict | None = None) -> dict:
    """Execute a pipeline stage directly in FastAPI when n8n webhooks are not active yet."""
    flags = payload or {}
    if path == "run-research":
        posts = collect_posts_for_watchlist()
        scored = score_and_store_posts([ScrapedPostInput(**p) for p in posts])
        recs = generate_five_recommendations()
        return {"orchestrator": "worker_direct_fallback", "collected": len(posts), "scored": len(scored), **recs}
    if path == "run-planning":
        cal = build_sample_calendar(BuildCalendarRequest(include_blocker_test=True))
        loc = localise_passed_calendar() if cal.get("passed_count", 0) > 0 else {"versions_created": 0}
        return {"orchestrator": "worker_direct_fallback", "calendar": cal, "localisation": loc}
    if path == "run-production":
        out: dict = {"orchestrator": "worker_direct_fallback"}
        if flags.get("run_stream_a", True):
            out["stream_a"] = render_stream_a_designs()
        if flags.get("run_stream_b", True):
            out["stream_b"] = render_stream_b_videos()
        if flags.get("run_stream_c", True):
            out["stream_c"] = process_employee_sample_video()
        return out
    raise HTTPException(status_code=404, detail=f"Unknown stage '{path}'")


def _bootstrap_demo_if_empty() -> None:
    """Populate an initial demo batch on a brand-new empty DB so the first visitor sees a working portal."""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS c FROM content_recommendations")
                rec_count = int(cur.fetchone()["c"])
                cur.execute("SELECT COUNT(*) AS c FROM content_calendar")
                cal_count = int(cur.fetchone()["c"])
        if rec_count > 0 or cal_count > 0:
            return

        _set_pipeline_status(
            running=True,
            step="all",
            active_stage="Stage 1: Initializing Demo Batch...",
            message="Preparing sample Swiss demo posts, translations, and media previews...",
            started_at=datetime.now(timezone.utc).isoformat(),
            finished_at=None,
            last_error=None,
        )
        posts = collect_mock_posts_for_watchlist()
        score_and_store_posts([ScrapedPostInput(**p) for p in posts])
        generate_five_recommendations()

        _set_pipeline_status(
            active_stage="Stage 2: Guardrail Gate & EN/FR/DE Drafting",
            message="Validating Swiss offers and drafting DE/EN/FR versions...",
        )
        cal = build_sample_calendar(BuildCalendarRequest(include_blocker_test=True))
        if cal.get("passed_count", 0) > 0:
            localise_passed_calendar()

        _set_pipeline_status(
            active_stage="Stage 3: Rendering Demo Media",
            message="Rendering branded designs and 9:16 preview videos...",
        )
        render_stream_a_designs()
        render_stream_b_videos()
        process_employee_sample_video()

        _set_pipeline_status(
            running=False,
            active_stage="Completed",
            message="Initial demo batch ready.",
            finished_at=datetime.now(timezone.utc).isoformat(),
        )
    except Exception as exc:
        print(f"[Demo Bootstrap] Initial demo seed skipped/failed: {exc}")
        _set_pipeline_status(
            running=False,
            active_stage="Failed",
            message=f"Demo bootstrap failed: {exc}",
            finished_at=datetime.now(timezone.utc).isoformat(),
            last_error=str(exc),
        )


def _maybe_start_demo_bootstrap() -> None:
    """Start background demo seeding on fresh databases when AUTO_SEED_DEMO=true."""
    if os.getenv("AUTO_SEED_DEMO", "true").strip().lower() != "true":
        return
    t = threading.Thread(target=_bootstrap_demo_if_empty, name="demo-bootstrap", daemon=True)
    t.start()


def _call_n8n_webhook(path: str, payload: dict | None = None) -> dict:
    """Trigger an active n8n workflow webhook inside the Docker network, with optional demo fallback."""
    n8n_base = os.getenv("N8N_INTERNAL_URL", "http://n8n:5678").rstrip("/")
    n8n_hint = os.getenv("N8N_PUBLIC_URL", "").strip() or "your n8n instance"
    allow_fallback = os.getenv("DEMO_N8N_FALLBACK", "true").strip().lower() == "true"
    url = f"{n8n_base}/webhook/{path}"
    body_bytes = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(url, data=body_bytes, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=360) as resp:
            raw = resp.read().decode("utf-8") or "{}"
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:240]
        if exc.code == 404:
            if allow_fallback:
                print(f"[Pipeline] n8n webhook '/webhook/{path}' returned 404; running direct demo fallback.")
                return _run_direct_stage_fallback(path, payload)
            raise HTTPException(
                status_code=400,
                detail=f"Workflow webhook '/webhook/{path}' is not Active in n8n yet. Open {n8n_hint} and turn on the Active toggle for this workflow.",
            ) from exc
        raise HTTPException(status_code=502, detail=f"n8n returned HTTP {exc.code}: {body}") from exc
    except Exception as exc:
        if allow_fallback:
            print(f"[Pipeline] Could not reach n8n ({exc}); running direct demo fallback for '{path}'.")
            return _run_direct_stage_fallback(path, payload)
        raise HTTPException(status_code=502, detail=f"Could not reach n8n: {exc}") from exc


@app.post("/api/pipeline/trigger/{step}")
def api_trigger_n8n_step(
    step: str,
    req: PipelineTriggerRequest = Body(default=PipelineTriggerRequest()),
) -> dict:
    """Trigger n8n workflows directly from the Approval Dashboard (with selective Stage 3 stream flags)."""
    webhook_map = {
        "research": ["run-research"],
        "planning": ["run-planning"],
        "production": ["run-production"],
        "all": ["run-research", "run-planning", "run-production"],
    }
    paths = webhook_map.get(step)
    if not paths:
        raise HTTPException(status_code=404, detail="Unknown pipeline step")

    stream_flags = {
        "run_stream_a": req.run_stream_a,
        "run_stream_b": req.run_stream_b,
        "run_stream_c": req.run_stream_c,
    }
    stage_labels = {
        "run-research": "Stage 1: Research & Outlier Scoring",
        "run-planning": "Stage 2: Guardrail Gate & EN/FR/DE Drafting",
        "run-production": "Stage 3: Selective Media Production",
    }

    now_iso = datetime.now(timezone.utc).isoformat()
    _set_pipeline_status(
        running=True,
        step=step,
        active_stage=stage_labels.get(paths[0], step),
        message=f"Running {step}...",
        selected_streams=stream_flags,
        started_at=now_iso,
        finished_at=None,
        last_error=None,
    )
    results = {}
    try:
        for p in paths:
            _set_pipeline_status(
                active_stage=stage_labels.get(p, p),
                message=f"Executing n8n webhook /webhook/{p}...",
            )
            results[p] = _call_n8n_webhook(p, stream_flags if p == "run-production" else {})
        _set_pipeline_status(
            running=False,
            active_stage="Completed",
            message=f"Completed '{step}' cleanly.",
            finished_at=datetime.now(timezone.utc).isoformat(),
        )
        return {"triggered": paths, "selected_streams": stream_flags, "results": results}
    except Exception as exc:
        _set_pipeline_status(
            running=False,
            active_stage="Failed",
            message=str(getattr(exc, "detail", exc)),
            finished_at=datetime.now(timezone.utc).isoformat(),
            last_error=str(getattr(exc, "detail", exc)),
        )
        raise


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


def _revalidate_guardrail_calendar(guardrail_id: int, product_code: str, reset_versions: bool = False) -> list[dict]:
    """Re-run guardrail checks on all calendar items using this offer; reset approved versions if commercial terms changed."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, planned_date FROM content_calendar WHERE guardrail_id = %s ORDER BY id",
                (guardrail_id,),
            )
            cals = cur.fetchall()
            if reset_versions and cals:
                cal_ids = [c["id"] for c in cals]
                cur.execute(
                    """
                    UPDATE content_versions
                    SET status = 'PENDING_HUMAN_APPROVAL',
                        preview_media_url = NULL
                    WHERE calendar_id = ANY(%s)
                      AND status != 'SUPERSEDED'
                    """,
                    (cal_ids,),
                )

    results: list[dict] = []
    for c in cals:
        res = validate_guardrail(
            GuardrailValidationRequest(
                product_code=product_code,
                planned_date=c["planned_date"],
                calendar_id=c["id"],
            )
        )
        results.append({"calendar_id": c["id"], "status": res.status, "errors": res.errors})
    return results


@app.post("/api/guardrails")
def api_create_guardrail(req: GuardrailCreateRequest) -> dict:
    """Add a new approved Domino's product, price, offer scheme, and DE/EN/FR disclaimers."""
    code = req.product_code.strip().upper().replace(" ", "_")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM brand_guardrails WHERE product_code = %s", (code,))
            if cur.fetchone():
                raise HTTPException(status_code=409, detail=f"Product code '{code}' already exists.")
            cur.execute(
                """
                INSERT INTO brand_guardrails (
                    product_code, product_name, price_chf, promo_terms,
                    valid_from, valid_until, disclaimer_en, disclaimer_fr, disclaimer_de, is_active
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    code,
                    req.product_name.strip(),
                    req.price_chf,
                    (req.promo_terms or "").strip() or None,
                    req.valid_from,
                    req.valid_until,
                    (req.disclaimer_en or "").strip() or None,
                    (req.disclaimer_fr or "").strip() or None,
                    (req.disclaimer_de or "").strip() or None,
                    req.is_active,
                ),
            )
            created = cur.fetchone()
    return {"created": True, "guardrail": created}


@app.put("/api/guardrails/{guardrail_id}")
def api_update_guardrail(guardrail_id: int, req: GuardrailUpdateRequest) -> dict:
    """Update an existing offer/price/validity/disclaimer and re-validate all linked calendar posts."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM brand_guardrails WHERE id = %s", (guardrail_id,))
            existing = cur.fetchone()
            if not existing:
                raise HTTPException(status_code=404, detail="Offer record not found")

            updates = req.model_dump(exclude_unset=True)
            if not updates:
                return {"updated": False, "guardrail": existing, "revalidated_calendar": []}

            new_name = (updates["product_name"].strip() if "product_name" in updates and updates["product_name"] is not None else existing["product_name"])
            new_price = updates["price_chf"] if "price_chf" in updates else existing["price_chf"]
            new_terms = ((updates["promo_terms"] or "").strip() or None) if "promo_terms" in updates else existing["promo_terms"]
            new_from = updates["valid_from"] if "valid_from" in updates else existing["valid_from"]
            new_until = updates["valid_until"] if "valid_until" in updates else existing["valid_until"]
            new_den = ((updates["disclaimer_en"] or "").strip() or None) if "disclaimer_en" in updates else existing["disclaimer_en"]
            new_dfr = ((updates["disclaimer_fr"] or "").strip() or None) if "disclaimer_fr" in updates else existing["disclaimer_fr"]
            new_dde = ((updates["disclaimer_de"] or "").strip() or None) if "disclaimer_de" in updates else existing["disclaimer_de"]
            new_active = updates["is_active"] if "is_active" in updates and updates["is_active"] is not None else existing["is_active"]

            commercial_changed = (
                str(new_name) != str(existing["product_name"])
                or (float(new_price) if new_price is not None else None) != (float(existing["price_chf"]) if existing["price_chf"] is not None else None)
                or str(new_terms or "") != str(existing["promo_terms"] or "")
                or str(new_den or "") != str(existing["disclaimer_en"] or "")
                or str(new_dfr or "") != str(existing["disclaimer_fr"] or "")
                or str(new_dde or "") != str(existing["disclaimer_de"] or "")
            )

            cur.execute(
                """
                UPDATE brand_guardrails
                SET product_name = %s,
                    price_chf = %s,
                    promo_terms = %s,
                    valid_from = %s,
                    valid_until = %s,
                    disclaimer_en = %s,
                    disclaimer_fr = %s,
                    disclaimer_de = %s,
                    is_active = %s,
                    updated_at = NOW()
                WHERE id = %s
                RETURNING *
                """,
                (new_name, new_price, new_terms, new_from, new_until, new_den, new_dfr, new_dde, new_active, guardrail_id),
            )
            updated = cur.fetchone()

    revalidated = _revalidate_guardrail_calendar(
        guardrail_id, updated["product_code"], reset_versions=commercial_changed
    )
    return {
        "updated": True,
        "commercial_changed": commercial_changed,
        "guardrail": updated,
        "revalidated_calendar": revalidated,
    }


@app.delete("/api/guardrails/{guardrail_id}")
def api_delete_guardrail(guardrail_id: int) -> dict:
    """Delete an unused offer, or safely deactivate (is_active=FALSE) if linked to calendar posts."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM brand_guardrails WHERE id = %s", (guardrail_id,))
            existing = cur.fetchone()
            if not existing:
                raise HTTPException(status_code=404, detail="Offer record not found")

            cur.execute("SELECT COUNT(*) AS c FROM content_calendar WHERE guardrail_id = %s", (guardrail_id,))
            ref_count = int(cur.fetchone()["c"])
            if ref_count > 0:
                cur.execute(
                    "UPDATE brand_guardrails SET is_active = FALSE, updated_at = NOW() WHERE id = %s RETURNING *",
                    (guardrail_id,),
                )
                archived = cur.fetchone()
                mode = "archived"
            else:
                cur.execute("DELETE FROM brand_guardrails WHERE id = %s", (guardrail_id,))
                archived = None
                mode = "deleted"

    revalidated = (
        _revalidate_guardrail_calendar(guardrail_id, existing["product_code"], reset_versions=False)
        if mode == "archived"
        else []
    )
    return {
        "mode": mode,
        "guardrail_id": guardrail_id,
        "referenced_posts": ref_count,
        "guardrail": archived,
        "revalidated_calendar": revalidated,
    }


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


@app.post("/api/versions/{version_id}/reset-review")
def api_reset_version_review(
    version_id: int,
    req: UndoReviewRequest = UndoReviewRequest(),
) -> dict:
    """Undo Approve/Reject on a single language version and return it to PENDING_HUMAN_APPROVAL."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, status FROM content_versions WHERE id = %s", (version_id,))
            version = cur.fetchone()
            if not version:
                raise HTTPException(status_code=404, detail="Content version not found")
            if version["status"] == "SUPERSEDED":
                raise HTTPException(status_code=400, detail="Superseded versions cannot be restored")

            cur.execute(
                "UPDATE content_versions SET status = 'PENDING_HUMAN_APPROVAL' "
                "WHERE id = %s RETURNING id, status, is_publishing_ready",
                (version_id,),
            )
            updated = cur.fetchone()
            cur.execute(
                """
                INSERT INTO approval_logs (content_version_id, reviewer_name, action, feedback)
                VALUES (%s, %s, 'UNDO_TO_PENDING', %s)
                """,
                (version_id, req.reviewer_name, f"Reverted from {version['status']}: {req.feedback}"),
            )
    return updated


@app.post("/api/calendar/{calendar_id}/reset-review")
def api_reset_calendar_review(
    calendar_id: int,
    req: UndoReviewRequest = UndoReviewRequest(),
) -> dict:
    """Undo Approve/Reject for all active language versions of a post, returning it to PENDING_HUMAN_APPROVAL."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, status FROM content_versions
                WHERE calendar_id = %s AND status != 'SUPERSEDED'
                """,
                (calendar_id,),
            )
            versions = cur.fetchall()
            if not versions:
                raise HTTPException(status_code=404, detail="No active versions found for this post")

            restored_ids: list[int] = []
            for v in versions:
                if v["status"] == "PENDING_HUMAN_APPROVAL":
                    continue
                cur.execute(
                    "UPDATE content_versions SET status = 'PENDING_HUMAN_APPROVAL' WHERE id = %s",
                    (v["id"],),
                )
                cur.execute(
                    """
                    INSERT INTO approval_logs (content_version_id, reviewer_name, action, feedback)
                    VALUES (%s, %s, 'UNDO_TO_PENDING', %s)
                    """,
                    (v["id"], req.reviewer_name, f"Reverted post from {v['status']}: {req.feedback}"),
                )
                restored_ids.append(v["id"])

    return {"calendar_id": calendar_id, "restored_version_ids": restored_ids, "status": "PENDING_HUMAN_APPROVAL"}


@app.post("/api/versions/{version_id}/mark-published")
def api_mark_version_published(version_id: int, req: MarkPublishedRequest = MarkPublishedRequest()) -> dict:
    """Track manual client publishing status for APPROVED versions (Trial remains PREVIEW_ONLY)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, status FROM content_versions WHERE id = %s", (version_id,))
            ver = cur.fetchone()
            if not ver:
                raise HTTPException(status_code=404, detail="Content version not found")
            if ver["status"] != "APPROVED":
                raise HTTPException(
                    status_code=400,
                    detail="Only APPROVED versions can be marked as published.",
                )
            cur.execute(
                """
                UPDATE content_versions
                SET is_published = %s,
                    published_at = CASE WHEN %s THEN NOW() ELSE NULL END,
                    published_by = CASE WHEN %s THEN %s ELSE NULL END
                WHERE id = %s
                RETURNING id, status, is_publishing_ready, is_published, published_at, published_by
                """,
                (req.published, req.published, req.published, req.published_by, version_id),
            )
            return cur.fetchone()


@app.post("/api/calendar/{calendar_id}/mark-published")
def api_mark_calendar_published(calendar_id: int, req: MarkPublishedRequest = MarkPublishedRequest()) -> dict:
    """Mark all APPROVED active language versions of a post as published (manual tracking)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, status FROM content_versions
                WHERE calendar_id = %s AND status = 'APPROVED'
                """,
                (calendar_id,),
            )
            approved = cur.fetchall()
            if not approved:
                raise HTTPException(
                    status_code=400,
                    detail="No APPROVED versions found for this post.",
                )
            ids = [r["id"] for r in approved]
            cur.execute(
                """
                UPDATE content_versions
                SET is_published = %s,
                    published_at = CASE WHEN %s THEN NOW() ELSE NULL END,
                    published_by = CASE WHEN %s THEN %s ELSE NULL END
                WHERE id = ANY(%s)
                RETURNING id
                """,
                (req.published, req.published, req.published, req.published_by, ids),
            )
            updated_ids = [r["id"] for r in cur.fetchall()]
    return {"calendar_id": calendar_id, "updated_version_ids": updated_ids, "is_published": req.published}


@app.get("/api/reminders")
def api_get_reminders() -> dict:
    """Return SMTP configuration status, pending/unpublished counts, and recent reminder jobs."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS c
                FROM content_versions cv
                JOIN content_calendar cc ON cc.id = cv.calendar_id
                WHERE cc.validation_status = 'PASSED'
                  AND cv.status IN ('PENDING_HUMAN_APPROVAL', 'REVISION_REQUESTED')
                """
            )
            pending_count = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(*) AS c
                FROM content_versions cv
                JOIN content_calendar cc ON cc.id = cv.calendar_id
                WHERE cc.validation_status = 'PASSED'
                  AND cv.status = 'APPROVED'
                  AND COALESCE(cv.is_published, FALSE) = FALSE
                """
            )
            approved_unpublished_count = int(cur.fetchone()["c"])
            cur.execute("SELECT * FROM reminder_jobs ORDER BY id DESC LIMIT 20")
            jobs = cur.fetchall()

    return {
        "smtp_configured": is_smtp_configured(),
        "pending_approvals_count": pending_count,
        "approved_unpublished_count": approved_unpublished_count,
        "jobs": jobs,
    }


@app.post("/api/reminders/send")
def api_send_reminder(req: SendReminderRequest) -> dict:
    """Send immediately ('now') or schedule ('1m','6h','12h','24h') an SMTP reminder email."""
    if "@" not in req.recipient_email:
        raise HTTPException(status_code=400, detail="Please enter a valid recipient email address.")
    job = schedule_or_send_reminder(req.recipient_email, req.reminder_type, req.delay)
    return {"smtp_configured": is_smtp_configured(), "job": job}


@app.post("/api/calendar/{calendar_id}/reschedule")
def api_reschedule_calendar(calendar_id: int, req: RescheduleRequest) -> dict:
    """Reschedule a calendar post to a new date and immediately re-run brand_guardrails validation."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cc.id, bg.product_code
                FROM content_calendar cc
                LEFT JOIN brand_guardrails bg ON bg.id = cc.guardrail_id
                WHERE cc.id = %s
                """,
                (calendar_id,),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Calendar post not found")
            cur.execute(
                "UPDATE content_calendar SET planned_date = %s WHERE id = %s",
                (req.planned_date, calendar_id),
            )

    if row.get("product_code"):
        val = validate_guardrail(
            GuardrailValidationRequest(
                product_code=row["product_code"],
                planned_date=req.planned_date,
                calendar_id=calendar_id,
            )
        )
        return {
            "calendar_id": calendar_id,
            "planned_date": str(req.planned_date),
            "validation_status": val.status,
            "errors": val.errors,
        }
    return {"calendar_id": calendar_id, "planned_date": str(req.planned_date), "validation_status": "PENDING", "errors": []}


@app.post("/api/versions/{version_id}/revise")
def api_revise_version(version_id: int, req: ReviseVersionRequest) -> dict:
    """Supersede the old version, create v+1 in PENDING_HUMAN_APPROVAL, and re-render its media preview."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM content_versions WHERE id = %s", (version_id,))
            old = cur.fetchone()
            if not old:
                raise HTTPException(status_code=404, detail="Content version not found")

            new_ost = list(old["on_screen_text"] or [])
            new_payload = json.loads(json.dumps(old["editable_payload_json"])) if old["editable_payload_json"] else None
            if req.headline is not None and req.headline.strip():
                hl = req.headline.strip()
                if new_ost:
                    new_ost[0] = hl[:40]
                else:
                    new_ost = [hl[:40]]
                if isinstance(new_payload, dict):
                    src_type = old["editable_source_type"]
                    if src_type == "CANVA_DESIGN":
                        fields = dict(new_payload.get("autofill_fields") or {})
                        fields["slide_1_headline"] = hl
                        new_payload["autofill_fields"] = fields
                    elif src_type == "CREATOMATE_RENDERSCRIPT":
                        for el in new_payload.get("elements") or []:
                            if isinstance(el, dict) and el.get("id") == "hook_caption":
                                el["text"] = hl
                    elif src_type == "EMPLOYEE_FILMING_BRIEF":
                        new_payload["hook"] = hl

            cur.execute("UPDATE content_versions SET status = 'SUPERSEDED' WHERE id = %s", (version_id,))
            cur.execute(
                """
                INSERT INTO content_versions (
                    calendar_id, language, version_number, caption, on_screen_text,
                    voiceover_script, editable_source_type, editable_source_ref,
                    editable_payload_json, preview_media_url, status
                )
                VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s::jsonb, NULL, 'PENDING_HUMAN_APPROVAL')
                RETURNING id, version_number, status, is_publishing_ready
                """,
                (
                    old["calendar_id"],
                    old["language"],
                    old["version_number"] + 1,
                    req.caption,
                    json.dumps(new_ost),
                    req.voiceover_script if req.voiceover_script is not None else old["voiceover_script"],
                    old["editable_source_type"],
                    old["editable_source_ref"],
                    json.dumps(new_payload) if new_payload else None,
                ),
            )
            created = cur.fetchone()

    rerender_info = None
    if req.rerender_media:
        try:
            rerender_info = render_single_version_media(created["id"])
        except Exception as exc:
            rerender_info = {"rendered": False, "error": str(exc)}
    return {"superseded_version_id": version_id, "new_version": created, "rerender": rerender_info}


@app.post("/api/demo/seed-review-item")
def api_seed_demo_review_item() -> dict:
    """Seed one valid EN/FR/DE AI video item (with rendered previews) and one blocked expired-offer item."""
    today = date.today()
    valid_check = validate_guardrail(
        GuardrailValidationRequest(product_code="CH_MEAL_DUO_2026", planned_date=today)
    )
    blocked_check = validate_guardrail(
        GuardrailValidationRequest(product_code="CH_EXPIRED_TEST_OFFER", planned_date=today)
    )

    seeded_version_ids: list[int] = []
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO content_calendar (
                    guardrail_id, campaign_name, platform, format, production_stream,
                    planned_date, master_language, validation_status, validation_errors
                )
                VALUES (%s, %s, 'tiktok', 'tiktok_video', 'ai_video', %s, 'en', %s, %s::jsonb)
                RETURNING id
                """,
                (
                    valid_check.guardrail["id"],
                    "Swiss Duo Deal: Winter Launch (Demo)",
                    today,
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
                    RETURNING id
                    """,
                    (valid_cal_id, lang, caption, caption, f"creatomate://demo-duo-{lang}", json.dumps(rs)),
                )
                seeded_version_ids.append(cur.fetchone()["id"])

            cur.execute(
                """
                INSERT INTO content_calendar (
                    guardrail_id, campaign_name, platform, format, production_stream,
                    planned_date, master_language, validation_status, validation_errors
                )
                VALUES (%s, %s, 'instagram', 'carousel', 'ai_design', %s, 'en', %s, %s::jsonb)
                """,
                (
                    blocked_check.guardrail["id"],
                    "Blocked Expired Offer Test",
                    today,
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

    rendered_count = 0
    for vid in seeded_version_ids:
        try:
            info = render_single_version_media(vid)
            if info.get("rendered"):
                rendered_count += 1
        except Exception as exc:
            print(f"[Demo Seed] Media render skipped for version {vid}: {exc}")

    return {
        "seeded_valid_calendar_id": valid_cal_id,
        "rendered_previews": rendered_count,
        "blocked_errors": blocked_check.errors,
    }
