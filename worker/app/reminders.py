import html
import os
import smtplib
import threading
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from app.db import get_conn

DELAY_SECONDS_MAP = {
    "now": 0,
    "1m": 60,
    "6h": 6 * 3600,
    "12h": 12 * 3600,
    "24h": 24 * 3600,
}

_SCHEDULER_STARTED = False
_SCHEDULER_LOCK = threading.Lock()


def is_smtp_configured() -> bool:
    """Return True when SMTP_HOST and SMTP_USER/SMTP_FROM are set for live email reminders."""
    host = os.getenv("SMTP_HOST", "").strip()
    sender = (os.getenv("SMTP_FROM", "") or os.getenv("SMTP_USER", "")).strip()
    return bool(host and sender)


def _fetch_reminder_items(reminder_type: str) -> list[dict]:
    """Query Postgres for Pending Approvals or Approved & Unpublished active versions."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            if reminder_type == "PENDING_APPROVALS":
                cur.execute(
                    """
                    SELECT cv.id AS version_id, cv.calendar_id, cv.language, cv.version_number,
                           cv.status, cc.campaign_name, cc.platform, cc.planned_date
                    FROM content_versions cv
                    JOIN content_calendar cc ON cc.id = cv.calendar_id
                    WHERE cc.validation_status = 'PASSED'
                      AND cv.status IN ('PENDING_HUMAN_APPROVAL', 'REVISION_REQUESTED')
                    ORDER BY cc.planned_date ASC, cv.calendar_id ASC, cv.language ASC
                    """
                )
            else:
                cur.execute(
                    """
                    SELECT cv.id AS version_id, cv.calendar_id, cv.language, cv.version_number,
                           cv.status, cc.campaign_name, cc.platform, cc.planned_date
                    FROM content_versions cv
                    JOIN content_calendar cc ON cc.id = cv.calendar_id
                    WHERE cc.validation_status = 'PASSED'
                      AND cv.status = 'APPROVED'
                      AND COALESCE(cv.is_published, FALSE) = FALSE
                    ORDER BY cc.planned_date ASC, cv.calendar_id ASC, cv.language ASC
                    """
                )
            return cur.fetchall()


def _build_reminder_email(recipient_email: str, reminder_type: str, items: list[dict]) -> EmailMessage:
    """Build a Domino's-branded HTML + plain-text SMTP reminder message."""
    portal_url = (os.getenv("PUBLIC_BASE_URL", "").strip() or "http://localhost:8000").rstrip("/") + "/dashboard"
    sender = (os.getenv("SMTP_FROM", "") or os.getenv("SMTP_USER", "dominos-bot@localhost")).strip()
    is_pending = reminder_type == "PENDING_APPROVALS"
    subject = (
        f"[Domino's CH] {len(items)} item(s) waiting for approval"
        if is_pending
        else f"[Domino's CH] {len(items)} approved item(s) ready to publish"
    )
    heading = "Pending Human Approvals" if is_pending else "Approved & Not Yet Marked Published"
    intro = (
        "These multilingual drafts are waiting for your review in the Content Review Portal:"
        if is_pending
        else "These versions are APPROVED and waiting to be marked published after posting:"
    )

    lines_txt = [intro, ""]
    rows_html = []
    for it in items:
        lang = str(it["language"]).upper()
        lines_txt.append(
            f"- {it['campaign_name']} | {it['platform'].upper()} | {lang} v{it['version_number']} | Planned: {it['planned_date']} ({it['status']})"
        )
        rows_html.append(
            f"<tr>"
            f"<td style='padding:8px;border-bottom:1px solid #e2e8f0;'>{html.escape(str(it['campaign_name']))}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e2e8f0;'>{html.escape(str(it['platform']).upper())}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e2e8f0;'>{lang} v{it['version_number']}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e2e8f0;'>{it['planned_date']}</td>"
            f"</tr>"
        )
    lines_txt.extend(["", f"Open Review Portal: {portal_url}"])

    html_body = f"""
    <div style="font-family:Arial,sans-serif;max-width:680px;margin:0 auto;border:1px solid #e2e8f0;border-radius:10px;overflow:hidden;">
      <div style="background:#006491;color:#fff;padding:16px 20px;border-top:5px solid #e31837;">
        <h2 style="margin:0;font-size:18px;">Domino's Switzerland | {heading}</h2>
      </div>
      <div style="padding:18px 20px;color:#0f172a;">
        <p style="margin-top:0;">{intro}</p>
        <table style="width:100%;border-collapse:collapse;font-size:13px;">
          <thead>
            <tr style="background:#f8fafc;text-align:left;">
              <th style="padding:8px;border-bottom:1px solid #cbd5e1;">Post</th>
              <th style="padding:8px;border-bottom:1px solid #cbd5e1;">Platform</th>
              <th style="padding:8px;border-bottom:1px solid #cbd5e1;">Lang / Ver</th>
              <th style="padding:8px;border-bottom:1px solid #cbd5e1;">Planned Date</th>
            </tr>
          </thead>
          <tbody>{''.join(rows_html)}</tbody>
        </table>
        <p style="margin-top:18px;">
          <a href="{html.escape(portal_url)}" style="background:#e31837;color:#fff;padding:10px 16px;text-decoration:none;border-radius:6px;font-weight:bold;">Open Content Review Portal</a>
        </p>
      </div>
    </div>
    """

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient_email
    msg.set_content("\n".join(lines_txt))
    msg.add_alternative(html_body, subtype="html")
    return msg


def _deliver_smtp(msg: EmailMessage) -> None:
    """Send EmailMessage via configured SMTP server (STARTTLS or SSL)."""
    host = os.getenv("SMTP_HOST", "").strip()
    port = int((os.getenv("SMTP_PORT", "587") or "587").strip())
    user = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASS", "").strip()
    use_tls = os.getenv("SMTP_USE_TLS", "true").strip().lower() == "true"

    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=20) as server:
            if user and password:
                server.login(user, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=20) as server:
            server.ehlo()
            if use_tls:
                server.starttls()
                server.ehlo()
            if user and password:
                server.login(user, password)
            server.send_message(msg)


def execute_reminder_job(job_id: int) -> dict:
    """Execute one scheduled reminder job immediately and update its DB status."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM reminder_jobs WHERE id = %s", (job_id,))
            job = cur.fetchone()
            if not job:
                raise ValueError(f"Reminder job {job_id} not found")

    items = _fetch_reminder_items(job["reminder_type"])
    if not items:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE reminder_jobs
                    SET status = 'SKIPPED_EMPTY', items_count = 0, sent_at = NOW(),
                        error_message = 'No matching items at send time'
                    WHERE id = %s RETURNING *
                    """,
                    (job_id,),
                )
                return cur.fetchone()

    if not is_smtp_configured():
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE reminder_jobs
                    SET status = 'FAILED', items_count = %s,
                        error_message = 'SMTP_HOST / SMTP_FROM not configured in .env'
                    WHERE id = %s RETURNING *
                    """,
                    (len(items), job_id),
                )
                return cur.fetchone()

    try:
        msg = _build_reminder_email(job["recipient_email"], job["reminder_type"], items)
        _deliver_smtp(msg)
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE reminder_jobs
                    SET status = 'SENT', items_count = %s, error_message = NULL, sent_at = NOW()
                    WHERE id = %s RETURNING *
                    """,
                    (len(items), job_id),
                )
                return cur.fetchone()
    except Exception as exc:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE reminder_jobs
                    SET status = 'FAILED', items_count = %s, error_message = %s
                    WHERE id = %s RETURNING *
                    """,
                    (len(items), str(exc)[:500], job_id),
                )
                return cur.fetchone()


def schedule_or_send_reminder(recipient_email: str, reminder_type: str, delay_label: str) -> dict:
    """Create a reminder job and send immediately if delay=='now', else queue for background worker."""
    delay_sec = DELAY_SECONDS_MAP[delay_label]
    scheduled_for = datetime.now(timezone.utc) + timedelta(seconds=delay_sec)
    items = _fetch_reminder_items(reminder_type)

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO reminder_jobs (recipient_email, reminder_type, delay_label, scheduled_for, items_count)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING *
                """,
                (recipient_email.strip(), reminder_type, delay_label, scheduled_for, len(items)),
            )
            job = cur.fetchone()

    if delay_label == "now":
        return execute_reminder_job(job["id"])
    return job


def _scheduler_loop() -> None:
    """Poll reminder_jobs every 10s and execute due scheduled reminders."""
    while True:
        try:
            with get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT id FROM reminder_jobs
                        WHERE status = 'SCHEDULED' AND scheduled_for <= NOW()
                        ORDER BY scheduled_for ASC
                        LIMIT 10
                        """
                    )
                    due_ids = [r["id"] for r in cur.fetchall()]
            for jid in due_ids:
                execute_reminder_job(jid)
        except Exception as exc:
            print(f"[Reminders] Scheduler tick error: {exc}")
        time.sleep(10)


def start_reminder_scheduler() -> None:
    """Start the background reminder scheduler thread once per worker process."""
    global _SCHEDULER_STARTED
    with _SCHEDULER_LOCK:
        if _SCHEDULER_STARTED:
            return
        t = threading.Thread(target=_scheduler_loop, daemon=True, name="smtp-reminder-scheduler")
        t.start()
        _SCHEDULER_STARTED = True
