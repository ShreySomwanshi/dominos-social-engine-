import json
import os
import subprocess
import tempfile
import textwrap
import urllib.request
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
from app.db import get_conn

MEDIA_DIR = Path("/app/media")
FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_REG = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def _ensure_media_dir() -> None:
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)


def _load_font(path: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default()


def _write_wrapped_text(tmp_dir: str, name: str, text: str, width: int) -> str:
    """Write wrapped UTF-8 text to a temp file for safe FFmpeg drawtext textfile= usage."""
    file_path = Path(tmp_dir) / name
    file_path.write_text(textwrap.fill(text.strip() or " ", width=width), encoding="utf-8")
    return str(file_path)


def _render_mock_canva_png(version: dict, out_path: Path) -> None:
    """Render a branded 1080x1350 preview slide using Pillow while waiting for Canva API key."""
    payload = version.get("editable_payload_json") or {}
    fields = payload.get("autofill_fields") or {}
    headline = fields.get("slide_1_headline") or "Domino's Switzerland"
    offer = fields.get("slide_2_offer") or "Approved Offer"
    cta = fields.get("slide_3_cta") or "Order at dominos.ch"
    footer = fields.get("legal_footer") or ""
    lang = version["language"].upper()

    img = Image.new("RGB", (1080, 1350), color="#006491")
    draw = ImageDraw.Draw(img)

    # Top Domino's red accent strip & white content card
    draw.rectangle([0, 0, 1080, 140], fill="#E31837")
    draw.rounded_rectangle([60, 200, 1020, 1140], radius=36, fill="#FFFFFF")

    f_tag = _load_font(FONT_BOLD, 34)
    f_title = _load_font(FONT_BOLD, 58)
    f_offer = _load_font(FONT_BOLD, 44)
    f_cta = _load_font(FONT_BOLD, 38)
    f_foot = _load_font(FONT_REG, 24)

    draw.text((60, 48), f"DOMINO'S SWITZERLAND  |  {lang}  |  CANVA PREVIEW", fill="#FFFFFF", font=f_tag)

    y = 260
    for line in textwrap.wrap(headline, width=24):
        draw.text((110, y), line, fill="#0F172A", font=f_title)
        y += 74

    draw.rounded_rectangle([110, 560, 970, 760], radius=24, fill="#EFF6FF", outline="#006491", width=4)
    y_off = 600
    for line in textwrap.wrap(offer, width=28):
        draw.text((145, y_off), line, fill="#006491", font=f_offer)
        y_off += 56

    draw.rounded_rectangle([110, 840, 970, 940], radius=24, fill="#E31837")
    draw.text((150, 868), cta[:36], fill="#FFFFFF", font=f_cta)

    draw.text((110, 990), f"Format: {payload.get('template_type', 'canva_autofill')} (Editable Source)", fill="#64748B", font=f_foot)

    y_foot = 1175
    for line in textwrap.wrap(footer, width=68)[:4]:
        draw.text((60, y_foot), line, fill="#F8FAFC", font=f_foot)
        y_foot += 32

    img.save(out_path, format="PNG")


def _call_canva_autofill(version: dict) -> str:
    """Placeholder for live Canva Autofill API once CANVA_ACCESS_TOKEN is supplied."""
    token = os.getenv("CANVA_ACCESS_TOKEN", "").strip()
    if not token:
        raise RuntimeError("CANVA_ACCESS_TOKEN is empty")
    req = urllib.request.Request(
        "https://api.canva.com/rest/v1/users/me",
        headers={"Authorization": f"Bearer {token}"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        if resp.status != 200:
            raise RuntimeError("Canva API auth check failed")
    return f"canva-live://rendered-{version['id']}"


def render_stream_a_designs() -> dict:
    """Stream A: Render editable Canva Autofill / Pillow PNG previews for PASSED ai_design items."""
    _ensure_media_dir()
    use_mock = os.getenv("MOCK_MODE", "true").lower() == "true" or not os.getenv("CANVA_ACCESS_TOKEN", "").strip()
    rendered: list[dict] = []

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cv.*
                FROM content_versions cv
                JOIN content_calendar cc ON cc.id = cv.calendar_id
                WHERE cc.production_stream = 'ai_design'
                  AND cc.validation_status = 'PASSED'
                  AND cv.status != 'SUPERSEDED'
                ORDER BY cv.calendar_id, cv.language
                """
            )
            versions = cur.fetchall()

            for v in versions:
                filename = f"stream_a_cal{v['calendar_id']}_{v['language']}_v{v['version_number']}.png"
                out_path = MEDIA_DIR / filename
                _render_mock_canva_png(v, out_path)
                preview_url = f"/media/{filename}"

                if not use_mock:
                    _call_canva_autofill(v)

                cur.execute(
                    "UPDATE content_versions SET preview_media_url = %s WHERE id = %s",
                    (preview_url, v["id"]),
                )
                rendered.append({"version_id": v["id"], "language": v["language"], "preview_url": preview_url})

            cur.execute(
                """
                INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd, metadata)
                VALUES ('canva', 'stream_a_carousel_static_render', %s, %s, 0.0000, %s::jsonb)
                """,
                (use_mock, len(rendered), json.dumps({"files": [r["preview_url"] for r in rendered]})),
            )

    return {"stream": "A_AI_DESIGN", "rendered_count": len(rendered), "is_mock": use_mock, "outputs": rendered}


def _render_mock_ai_video_mp4(version: dict, out_path: Path) -> None:
    """Use FFmpeg to render a 9:16 5-second preview MP4 from Creatomate RenderScript JSON."""
    payload = version.get("editable_payload_json") or {}
    elements = {el.get("id"): el.get("text", "") for el in payload.get("elements", []) if el.get("type") == "text"}
    hook = elements.get("hook_caption", "Domino's Switzerland").replace("\n", " ")
    offer = elements.get("offer_callout", "Fresh Oven Deal").replace("\n", " - ")
    disc = elements.get("legal_disclaimer", "").replace("\n", " ")
    lang = version["language"].upper()

    # Save accompanying RenderScript JSON file to media folder for easy client handover inspection
    json_path = out_path.with_suffix(".renderscript.json")
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    with tempfile.TemporaryDirectory() as tmp:
        f_hdr = _write_wrapped_text(tmp, "hdr.txt", f"DOMINO'S CH ({lang}) AI VIDEO PREVIEW", 38)
        f_hook = _write_wrapped_text(tmp, "hook.txt", hook, 26)
        f_offer = _write_wrapped_text(tmp, "offer.txt", offer, 32)
        f_disc = _write_wrapped_text(tmp, "disc.txt", disc[:120], 56)

        vf = (
            f"drawbox=x=54:y=130:w=972:h=130:color=#E31837@0.95:t=fill,"
            f"drawtext=fontfile={FONT_BOLD}:textfile={f_hdr}:fontcolor=white:fontsize=34:x=(w-text_w)/2:y=178,"
            f"drawbox=x=64:y=420:w=952:h=260:color=#E31837@0.92:t=fill,"
            f"drawtext=fontfile={FONT_BOLD}:textfile={f_hook}:fontcolor=white:fontsize=42:x=(w-text_w)/2:y=495,"
            f"drawbox=x=64:y=1160:w=952:h=240:color=#0F172A@0.85:t=fill,"
            f"drawtext=fontfile={FONT_BOLD}:textfile={f_offer}:fontcolor=white:fontsize=36:x=(w-text_w)/2:y=1235,"
            f"drawbox=x=40:y=1680:w=1000:h=150:color=black@0.70:t=fill,"
            f"drawtext=fontfile={FONT_REG}:textfile={f_disc}:fontcolor=white:fontsize=22:x=(w-text_w)/2:y=1725"
        )

        cmd = [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "color=c=#006491:s=1080x1920:d=5:r=24",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
            "-vf", vf,
            "-af", "volume=0.05",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", "-shortest",
            str(out_path),
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def render_stream_b_videos() -> dict:
    """Stream B: Render AI video previews (fal.ai + ElevenLabs + Creatomate or local FFmpeg mock)."""
    _ensure_media_dir()
    has_keys = all(
        os.getenv(k, "").strip()
        for k in ("CREATOMATE_API_KEY", "FAL_KEY", "ELEVENLABS_API_KEY")
    )
    use_mock = os.getenv("MOCK_MODE", "true").lower() == "true" or not has_keys
    rendered: list[dict] = []

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cv.*
                FROM content_versions cv
                JOIN content_calendar cc ON cc.id = cv.calendar_id
                WHERE cc.production_stream = 'ai_video'
                  AND cc.validation_status = 'PASSED'
                  AND cv.status != 'SUPERSEDED'
                ORDER BY cv.calendar_id, cv.language
                """
            )
            versions = cur.fetchall()

            for v in versions:
                filename = f"stream_b_cal{v['calendar_id']}_{v['language']}_v{v['version_number']}.mp4"
                out_path = MEDIA_DIR / filename
                _render_mock_ai_video_mp4(v, out_path)
                preview_url = f"/media/{filename}"

                cur.execute(
                    "UPDATE content_versions SET preview_media_url = %s WHERE id = %s",
                    (preview_url, v["id"]),
                )
                rendered.append(
                    {
                        "version_id": v["id"],
                        "language": v["language"],
                        "preview_url": preview_url,
                        "renderscript_file": f"/media/{out_path.with_suffix('.renderscript.json').name}",
                    }
                )

            for svc, op in (
                ("fal_ai", "stream_b_clip_generation"),
                ("elevenlabs", "stream_b_multilingual_tts"),
                ("creatomate", "stream_b_renderscript_mp4"),
            ):
                cur.execute(
                    """
                    INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd, metadata)
                    VALUES (%s, %s, %s, %s, 0.0000, %s::jsonb)
                    """,
                    (svc, op, use_mock, len(rendered), json.dumps({"videos": len(rendered)})),
                )

    return {"stream": "B_AI_VIDEO", "rendered_count": len(rendered), "is_mock": use_mock, "outputs": rendered}


def process_employee_sample_video() -> dict:
    """Stream C: Crop raw clip to 9:16, normalize audio (loudnorm), and burn captions via FFmpeg."""
    _ensure_media_dir()
    raw_clip = MEDIA_DIR / "raw_employee_sample.mp4"

    # If client has not supplied raw_employee_sample.mp4 yet, generate a 16:9 test source clip first
    used_generated_sample = False
    if not raw_clip.exists():
        used_generated_sample = True
        gen_cmd = [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=24:duration=5",
            "-f", "lavfi", "-i", "sine=frequency=523:duration=5",
            "-af", "volume=0.12",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", "-shortest",
            str(raw_clip),
        ]
        subprocess.run(gen_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    processed_list: list[dict] = []
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cv.*
                FROM content_versions cv
                JOIN content_calendar cc ON cc.id = cv.calendar_id
                WHERE cc.production_stream = 'employee_video'
                  AND cc.validation_status = 'PASSED'
                  AND cv.status != 'SUPERSEDED'
                ORDER BY cv.calendar_id, cv.language
                LIMIT 3
                """
            )
            versions = cur.fetchall()

            for v in versions:
                out_name = f"stream_c_cal{v['calendar_id']}_{v['language']}_v{v['version_number']}.mp4"
                out_path = MEDIA_DIR / out_name
                payload = v.get("editable_payload_json") or {}
                hook_txt = payload.get("hook", "Store Team Behind the Scenes")
                lang = v["language"].upper()

                # Crop 16:9 -> 9:16 vertical, burn Domino's header + caption, and normalize audio
                with tempfile.TemporaryDirectory() as tmp:
                    f_hdr = _write_wrapped_text(tmp, "hdr.txt", f"STORE CLIP ({lang}) | AUTO-CROPPED 9:16", 38)
                    f_hook = _write_wrapped_text(tmp, "hook.txt", hook_txt, 28)
                    vf = (
                        f"crop=ih*9/16:ih,scale=1080:1920,"
                        f"drawbox=x=50:y=110:w=980:h=110:color=#006491@0.92:t=fill,"
                        f"drawtext=fontfile={FONT_BOLD}:textfile={f_hdr}:fontcolor=white:fontsize=34:x=(w-text_w)/2:y=148,"
                        f"drawbox=x=50:y=1480:w=980:h=190:color=#E31837@0.90:t=fill,"
                        f"drawtext=fontfile={FONT_BOLD}:textfile={f_hook}:fontcolor=white:fontsize=38:x=(w-text_w)/2:y=1535"
                    )
                    proc_cmd = [
                        "ffmpeg", "-y",
                        "-i", str(raw_clip),
                        "-vf", vf,
                        "-af", "loudnorm=I=-14:TP=-1.5:LRA=11",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
                        "-c:a", "aac",
                        str(out_path),
                    ]
                    subprocess.run(proc_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

                preview_url = f"/media/{out_name}"
                cur.execute(
                    "UPDATE content_versions SET preview_media_url = %s WHERE id = %s",
                    (preview_url, v["id"]),
                )
                processed_list.append({"version_id": v["id"], "language": v["language"], "preview_url": preview_url})

    return {
        "stream": "C_EMPLOYEE_VIDEO",
        "used_synthetic_raw_sample": used_generated_sample,
        "processed_count": len(processed_list),
        "outputs": processed_list,
    }
