import copy
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from pydantic import BaseModel, Field


class RenderScriptRequest(BaseModel):
    language: str = Field(..., pattern="^(de|en|fr)$")
    hook_text: str
    offer_headline: str
    price_label: str
    disclaimer_text: str
    video_clip_url: str = "https://mock-cdn.dominos.ch/sample_fal_pizza_clip.mp4"
    voiceover_audio_url: str = "https://mock-cdn.dominos.ch/sample_elevenlabs_vo.mp3"
    duration_seconds: float = 12.0


def build_creatomate_renderscript(req: RenderScriptRequest) -> dict:
    """Build an editable Creatomate RenderScript JSON (9:16 vertical Reel/TikTok)."""
    return {
        "output_format": "mp4",
        "width": 1080,
        "height": 1920,
        "frame_rate": 30,
        "duration": req.duration_seconds,
        "metadata": {
            "language": req.language,
            "brand": "Dominos Switzerland",
            "editable_in": "Creatomate RenderScript",
        },
        "elements": [
            {
                "id": "bg_ai_video",
                "name": "Background AI Video (fal.ai)",
                "type": "video",
                "track": 1,
                "time": 0,
                "duration": req.duration_seconds,
                "source": req.video_clip_url,
                "fit": "cover",
                "volume": "0%",
            },
            {
                "id": "voiceover_track",
                "name": f"Voiceover ({req.language.upper()} ElevenLabs)",
                "type": "audio",
                "track": 2,
                "time": 0,
                "duration": req.duration_seconds,
                "source": req.voiceover_audio_url,
                "volume": "100%",
            },
            {
                "id": "brand_top_bar",
                "name": "Domino's Brand Accent Bar",
                "type": "shape",
                "track": 3,
                "time": 0,
                "duration": req.duration_seconds,
                "x": "50%",
                "y": "8%",
                "width": "90%",
                "height": "110 px",
                "path": "M 0 0 L 100 0 L 100 100 L 0 100 Z",
                "fill_color": "#006491",
            },
            {
                "id": "hook_caption",
                "name": "Opening Hook Text",
                "type": "text",
                "track": 4,
                "time": 0.2,
                "duration": 4.0,
                "x": "50%",
                "y": "24%",
                "width": "86%",
                "text": req.hook_text,
                "font_family": "Montserrat",
                "font_weight": "800",
                "font_size": "72 px",
                "fill_color": "#FFFFFF",
                "background_color": "rgba(227, 24, 55, 0.92)",
                "background_x_padding": "24%",
                "background_y_padding": "12%",
                "background_border_radius": "16%",
                "x_alignment": "50%",
            },
            {
                "id": "offer_callout",
                "name": "Approved Offer & Price",
                "type": "text",
                "track": 4,
                "time": 4.2,
                "duration": max(req.duration_seconds - 4.4, 3.0),
                "x": "50%",
                "y": "68%",
                "width": "88%",
                "text": f"{req.offer_headline}\n{req.price_label}",
                "font_family": "Montserrat",
                "font_weight": "800",
                "font_size": "64 px",
                "fill_color": "#FFFFFF",
                "background_color": "rgba(0, 100, 145, 0.92)",
                "background_x_padding": "22%",
                "background_y_padding": "14%",
                "background_border_radius": "18%",
                "x_alignment": "50%",
            },
            {
                "id": "legal_disclaimer",
                "name": f"Legal Disclaimer ({req.language.upper()})",
                "type": "text",
                "track": 5,
                "time": 0,
                "duration": req.duration_seconds,
                "x": "50%",
                "y": "84%",
                "width": "90%",
                "text": req.disclaimer_text,
                "font_family": "Montserrat",
                "font_weight": "500",
                "font_size": "24 px",
                "fill_color": "#F8FAFC",
                "background_color": "rgba(15, 23, 42, 0.72)",
                "x_alignment": "50%",
            },
        ],
    }


def _is_unreachable_url(url: str) -> bool:
    low = (url or "").strip().lower()
    return (
        not low
        or low.startswith("https://mock-cdn.dominos.ch")
        or "localhost" in low
        or "127.0.0.1" in low
    )


def prepare_creatomate_payload(
    renderscript: dict,
    duration_sec: float,
    hero_public_url: str | None = None,
    vo_public_url: str | None = None,
    hero_img_path: Path | None = None,
) -> dict:
    """Convert internal RenderScript JSON into a valid Creatomate /v2/renders payload."""
    payload = copy.deepcopy(renderscript)
    payload.pop("metadata", None)
    dur = round(max(4.0, float(duration_sec)), 2)
    payload["duration"] = dur
    payload["fill_color"] = "#032136"

    rect_path = "M 0 0 L 100 0 L 100 100 L 0 100 Z"
    hero_source = hero_public_url if (hero_public_url and hero_public_url.startswith("https://")) else None
    lang_label = str((renderscript.get("metadata") or {}).get("language") or "EN").upper()

    cleaned_elements: list[dict] = []
    for el in payload.get("elements") or []:
        if not isinstance(el, dict):
            continue
        el_id = el.get("id")
        if el_id == "bg_ai_video":
            if hero_source:
                cleaned_elements.append(
                    {
                        "id": "bg_ai_photo",
                        "name": "Background Food Photo (Ken Burns)",
                        "type": "image",
                        "track": 1,
                        "time": 0,
                        "duration": dur,
                        "source": hero_source,
                        "fit": "cover",
                        "animations": [
                            {
                                "type": "scale",
                                "start_scale": "100%",
                                "end_scale": "116%",
                                "easing": "linear",
                            }
                        ],
                    }
                )
                cleaned_elements.append(
                    {
                        "id": "bg_dark_scrim",
                        "name": "Contrast Scrim",
                        "type": "shape",
                        "track": 2,
                        "time": 0,
                        "duration": dur,
                        "x": "50%",
                        "y": "50%",
                        "width": "100%",
                        "height": "100%",
                        "path": rect_path,
                        "fill_color": "rgba(3, 33, 54, 0.28)",
                    }
                )
            elif not _is_unreachable_url(el.get("source", "")):
                el["duration"] = dur
                cleaned_elements.append(el)
            else:
                cleaned_elements.append(
                    {
                        "id": "bg_brand_canvas",
                        "name": "Domino's Midnight Navy Backdrop",
                        "type": "shape",
                        "track": 1,
                        "time": 0,
                        "duration": dur,
                        "x": "50%",
                        "y": "50%",
                        "width": "100%",
                        "height": "100%",
                        "path": rect_path,
                        "fill_color": "#032136",
                    }
                )
            continue

        if el_id == "voiceover_track":
            if vo_public_url:
                el["source"] = vo_public_url
                el["duration"] = dur
                cleaned_elements.append(el)
            elif not _is_unreachable_url(el.get("source", "")):
                el["duration"] = dur
                cleaned_elements.append(el)
            continue

        if el_id == "brand_top_bar":
            el.pop("border_radius", None)
            el["path"] = rect_path
            el["duration"] = dur
            cleaned_elements.append(el)
            cleaned_elements.append(
                {
                    "id": "brand_top_label",
                    "name": "Domino's Header Label",
                    "type": "text",
                    "track": 6,
                    "time": 0,
                    "duration": dur,
                    "x": "50%",
                    "y": "8%",
                    "width": "86%",
                    "text": f"DOMINO'S SWITZERLAND  |  {lang_label}",
                    "font_family": "Montserrat",
                    "font_weight": "800",
                    "font_size": "32 px",
                    "fill_color": "#FFFFFF",
                    "x_alignment": "50%",
                    "y_alignment": "50%",
                }
            )
            continue

        if el_id == "hook_caption":
            el["time"] = 0.0
            el["duration"] = round(min(3.5, dur * 0.5), 2)
        elif el_id == "offer_callout":
            t0 = round(min(3.6, dur * 0.52), 2)
            el["time"] = t0
            el["duration"] = round(max(1.5, dur - t0), 2)
        elif el_id == "legal_disclaimer":
            el["duration"] = dur

        cleaned_elements.append(el)

    payload["elements"] = cleaned_elements
    return payload


def _creatomate_request(method: str, path: str, api_key: str, payload: dict | None = None) -> dict | list:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "DominosSocialEngine/1.0",
    }
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"https://api.creatomate.com/v2{path}",
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Creatomate API {method} {path} HTTP {exc.code}: {err}") from exc


def render_with_creatomate_api(
    renderscript: dict,
    api_key: str,
    out_path: Path,
    duration_sec: float,
    hero_public_url: str | None = None,
    vo_public_url: str | None = None,
    hero_img_path: Path | None = None,
) -> dict:
    """Submit RenderScript JSON to Creatomate /v2/renders, poll until succeeded, and download MP4."""
    body = prepare_creatomate_payload(
        renderscript,
        duration_sec=duration_sec,
        hero_public_url=hero_public_url,
        vo_public_url=vo_public_url,
        hero_img_path=hero_img_path,
    )
    created = _creatomate_request("POST", "/renders", api_key, body)
    render_obj = created[0] if isinstance(created, list) else created
    render_id = render_obj.get("id")
    if not render_id:
        raise RuntimeError(f"Creatomate did not return a render id: {created}")

    status_obj = render_obj
    for _ in range(45):
        status = status_obj.get("status")
        if status == "succeeded" and status_obj.get("url"):
            break
        if status == "failed":
            raise RuntimeError(f"Creatomate render failed: {status_obj.get('error_message') or status_obj}")
        time.sleep(2)
        polled = _creatomate_request("GET", f"/renders/{render_id}", api_key)
        status_obj = polled[0] if isinstance(polled, list) else polled

    if status_obj.get("status") != "succeeded" or not status_obj.get("url"):
        raise RuntimeError(f"Creatomate render timed out (last status={status_obj.get('status')})")

    dl_url = status_obj["url"]
    dl_req = urllib.request.Request(dl_url, headers={"User-Agent": "DominosSocialEngine/1.0"})
    with urllib.request.urlopen(dl_req, timeout=90) as resp:
        out_path.write_bytes(resp.read())

    return {
        "render_id": render_id,
        "render_url": dl_url,
    }
