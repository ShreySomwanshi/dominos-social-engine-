import json
import os
import subprocess
import tempfile
import textwrap
import urllib.parse
import urllib.request
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageOps
from app.canva import _split_offer_and_price, create_or_autofill_design, get_brand_copy, get_valid_access_token
from app.creatomate import render_with_creatomate_api
from app.db import get_conn
from app.llm import generate_food_image, synthesize_voiceover

MEDIA_DIR = Path("/app/media")
STOCK_DIR = MEDIA_DIR / "stock"
DEFAULT_YOUTUBE_SAMPLE = "https://www.youtube.com/watch?v=IHY3X7fY6bY"
FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_REG = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def _ensure_media_dir() -> None:
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    STOCK_DIR.mkdir(parents=True, exist_ok=True)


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


def _probe_duration(media_path: Path, default_sec: float = 10.0) -> float:
    """Return duration in seconds using ffprobe."""
    res = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(media_path),
        ],
        capture_output=True,
        text=True,
    )
    try:
        val = float((res.stdout or "").strip())
        return val if val > 0.5 else default_sec
    except ValueError:
        return default_sec


def _ensure_raw_employee_clip(calendar_id: int | None = None) -> tuple[Path, str]:
    """Ensure raw clip exists (per-calendar upload first, then shared upload or YouTube sample)."""
    _ensure_media_dir()
    if calendar_id is not None:
        per_cal_clip = MEDIA_DIR / f"raw_employee_cal{calendar_id}.mp4"
        per_cal_marker = MEDIA_DIR / f".raw_employee_cal{calendar_id}_source.txt"
        if per_cal_clip.exists() and per_cal_clip.stat().st_size > 10_000:
            src_label = per_cal_marker.read_text(encoding="utf-8").strip() if per_cal_marker.exists() else f"upload:cal{calendar_id}"
            return per_cal_clip, src_label

    raw_clip = MEDIA_DIR / "raw_employee_sample.mp4"
    source_marker = MEDIA_DIR / ".raw_employee_source.txt"
    marker_val = source_marker.read_text(encoding="utf-8").strip() if source_marker.exists() else ""

    if raw_clip.exists() and raw_clip.stat().st_size > 10_000 and marker_val.startswith("upload:"):
        return raw_clip, marker_val

    bundled_default = STOCK_DIR / "employee_sample_default.mp4"
    valid_markers = {DEFAULT_YOUTUBE_SAMPLE, "bundled_default"}
    if raw_clip.exists() and raw_clip.stat().st_size >= 200_000 and marker_val in valid_markers:
        return raw_clip, f"cached:{marker_val}"

    try:
        fetch_youtube_employee_sample(DEFAULT_YOUTUBE_SAMPLE)
        return raw_clip, f"youtube:{DEFAULT_YOUTUBE_SAMPLE}"
    except Exception as exc:
        print(f"[Stream C] YouTube download failed, checking bundled/stock fallbacks: {exc}")
        if bundled_default.exists() and bundled_default.stat().st_size >= 100_000:
            raw_clip.write_bytes(bundled_default.read_bytes())
            source_marker.write_text("bundled_default", encoding="utf-8")
            return raw_clip, "bundled_default"

        broll_candidates = sorted(p for p in STOCK_DIR.glob("*_broll.mp4") if p.is_file() and p.stat().st_size >= 50_000)
        if broll_candidates:
            raw_clip.write_bytes(broll_candidates[0].read_bytes())
            source_marker.write_text("broll_fallback", encoding="utf-8")
            return raw_clip, f"broll:{broll_candidates[0].name}"

        stock_imgs = sorted(p for p in STOCK_DIR.glob("*.jpg") if p.is_file() and p.stat().st_size >= 10_000)
        if stock_imgs:
            hero = stock_imgs[0]
            kb_cmd = [
                "ffmpeg", "-y",
                "-loop", "1", "-t", "6", "-i", str(hero),
                "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=6",
                "-vf", "scale=1620:2880:force_original_aspect_ratio=increase,crop=1620:2880,zoompan=z='min(zoom+0.0012,1.15)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=144:s=1080x1920:fps=24,setsar=1",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
                "-c:a", "aac", "-shortest",
                str(raw_clip),
            ]
            subprocess.run(kb_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            source_marker.write_text("stock_ken_burns", encoding="utf-8")
            return raw_clip, f"stock_photo:{hero.name}"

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
        return raw_clip, f"synthetic_fallback: {exc}"


def _derive_media_slug_and_query(offer_hint: str) -> tuple[str, str, str, str]:
    """Map an offer/draft hint to (cache_slug, image_prompt, video_search_query, frame_timestamp)."""
    import hashlib
    import re

    raw = (offer_hint or "").strip()
    low = raw.lower()
    if "lava" in low or "cake" in low or "chocolate" in low:
        return (
            "lava_cake",
            "Appetizing studio food photography of warm molten chocolate lava cake next to a fresh pizza box on dark wood, moody warm lighting, no text, no watermark",
            "chocolate lava cake dessert",
            "00:00:08",
        )
    if "raclette" in low or "alpine" in low:
        return (
            "raclette",
            "Close-up appetizing food photography of golden bubbly melted Swiss raclette cheese pizza slice pulled hot on a wooden board, rich crust, warm lighting, no text",
            "melted cheese pizza",
            "00:00:03",
        )
    if "lunch" in low or "carry" in low:
        return (
            "lunch_pizza",
            "Top-angle overhead studio shot of freshly baked pepperoni and margherita medium pizza in an open cardboard delivery box on clean slate, vibrant, no text",
            "pepperoni pizza",
            "00:00:05",
        )
    if "duo" in low or ("2 medium" in low and "side" in low):
        return (
            "duo_deal",
            "Overhead lifestyle food photography of two fresh artisan pizzas with crispy golden garlic bread sides on a wooden table, warm evening lighting, no text",
            "pizza slice",
            "00:00:02",
        )

    cleaned = re.sub(r"post\s*#\d+\s*:\s*", "", raw, flags=re.IGNORECASE)
    cleaned = re.sub(r"\([^)]*\)", "", cleaned)
    cleaned = re.sub(r"chf\s*\d+(?:\.\d{2})?", "", cleaned, flags=re.IGNORECASE)
    words = re.findall(r"[a-zA-Z0-9]+", cleaned.lower())
    stop = {"the", "and", "for", "with", "limited", "edition", "offer", "deal", "new", "swiss", "dominos"}
    keywords = [w for w in words if len(w) >= 3 and w not in stop][:4]
    topic = " ".join(keywords) if keywords else "artisan pizza"
    slug_base = "_".join(keywords[:3]) if keywords else "custom"
    short_hash = hashlib.sha1(topic.encode("utf-8")).hexdigest()[:6]
    return (
        f"{slug_base}_{short_hash}",
        f"Appetizing studio food photography of {topic} pizza restaurant dish on dark slate, warm moody lighting, high resolution, no text, no watermark",
        topic,
        "00:00:02",
    )


def _fetch_stock_photo_to_path(query: str, out_path: Path) -> bool:
    """Download a free food photo via Pixabay or Pexels API when Gemini Image is unavailable."""
    pixabay_key = os.getenv("PIXABAY_API_KEY", "").strip()
    pexels_key = os.getenv("PEXELS_API_KEY", "").strip()
    img_url = None

    if pixabay_key:
        params = urllib.parse.urlencode({"key": pixabay_key, "q": query, "image_type": "photo", "per_page": 5})
        try:
            req = urllib.request.Request(
                f"https://pixabay.com/api/?{params}",
                headers={"User-Agent": "DominosSocialEngine/1.0"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                hits = json.loads(resp.read().decode("utf-8")).get("hits") or []
            if hits:
                img_url = hits[0].get("largeImageURL") or hits[0].get("webformatURL")
        except Exception as exc:
            print(f"[Pixabay Photo] Search failed for '{query}': {exc}")

    if not img_url and pexels_key:
        params = urllib.parse.urlencode({"query": query, "per_page": 5})
        try:
            req = urllib.request.Request(
                f"https://api.pexels.com/v1/search?{params}",
                headers={"Authorization": pexels_key, "User-Agent": "DominosSocialEngine/1.0"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                photos = json.loads(resp.read().decode("utf-8")).get("photos") or []
            if photos:
                src = photos[0].get("src") or {}
                img_url = src.get("large2x") or src.get("large") or src.get("medium")
        except Exception as exc:
            print(f"[Pexels Photo] Search failed for '{query}': {exc}")

    if not img_url:
        return False
    try:
        dl_req = urllib.request.Request(img_url, headers={"User-Agent": "DominosSocialEngine/1.0"})
        with urllib.request.urlopen(dl_req, timeout=30) as resp:
            out_path.write_bytes(resp.read())
        return out_path.exists() and out_path.stat().st_size > 5_000
    except Exception as exc:
        print(f"[Stock Photo] Download failed: {exc}")
        if out_path.exists():
            out_path.unlink()
        return False


def _get_food_hero_image(offer_hint: str) -> Path | None:
    """Return a cached appetizing food photo, or dynamically generate/download one matching the draft."""
    _ensure_media_dir()
    slug, prompt, query, ss = _derive_media_slug_and_query(offer_hint)

    img_path = STOCK_DIR / f"{slug}.jpg"
    if img_path.exists() and img_path.stat().st_size > 10_000:
        return img_path

    if generate_food_image(prompt, img_path) and img_path.exists():
        return img_path

    if _fetch_stock_photo_to_path(query, img_path):
        return img_path

    # Try extracting a crisp frame from a topic-matched B-roll video (Pixabay / Pexels / yt-dlp)
    try:
        broll_vid, _, _ = _get_pexels_food_video(offer_hint)
        if broll_vid and broll_vid.exists():
            res = subprocess.run(
                ["ffmpeg", "-y", "-ss", "00:00:01", "-i", str(broll_vid), "-vframes", "1", "-q:v", "2", str(img_path)],
                capture_output=True,
                text=True,
            )
            if res.returncode == 0 and img_path.exists() and img_path.stat().st_size > 5_000:
                return img_path
    except Exception as exc:
        print(f"[Stock] B-roll frame extraction failed: {exc}")

    # Automatic zero-cost fallback: extract crisp frame from bundled/employee clip or existing stock image
    try:
        raw_clip, _ = _ensure_raw_employee_clip()
        res = subprocess.run(
            ["ffmpeg", "-y", "-ss", ss, "-i", str(raw_clip), "-vframes", "1", "-q:v", "2", str(img_path)],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0 and img_path.exists() and img_path.stat().st_size > 5_000:
            return img_path
    except Exception as exc:
        print(f"[Stock] Frame extraction fallback failed: {exc}")
    existing = sorted(p for p in STOCK_DIR.glob("*.jpg") if p.is_file() and p.stat().st_size > 10_000)
    return existing[0] if existing else None


def _fetch_pixabay_video_url(query: str, api_key: str) -> str | None:
    """Query Pixabay free stock video API and return best MP4 download URL."""
    params = urllib.parse.urlencode({"key": api_key, "q": query, "video_type": "film", "per_page": 8})
    req = urllib.request.Request(
        f"https://pixabay.com/api/videos/?{params}",
        headers={"User-Agent": "DominosSocialEngine/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"[Pixabay] Search failed for '{query}': {exc}")
        return None

    hits = data.get("hits") or []
    # Prefer vertical/portrait hits first if available, else HD medium/large
    def _score_hit(h: dict) -> tuple[int, int]:
        vids = h.get("videos") or {}
        med = vids.get("medium") or vids.get("large") or {}
        w, ht = int(med.get("width") or 0), int(med.get("height") or 0)
        return (1 if ht >= w else 0, int(h.get("likes") or 0))

    for hit in sorted(hits, key=_score_hit, reverse=True):
        vids = hit.get("videos") or {}
        for size_key in ("medium", "large", "small"):
            url = (vids.get(size_key) or {}).get("url")
            if url:
                return url
    return None


def _get_pexels_food_video(offer_hint: str) -> tuple[Path | None, str | None, str | None]:
    """Fetch and cache a topic-matched HD food B-roll MP4 clip via Pixabay, Pexels, or yt-dlp."""
    _ensure_media_dir()
    slug, _, query, _ = _derive_media_slug_and_query(offer_hint)

    vid_path = STOCK_DIR / f"{slug}_broll.mp4"
    url_marker = STOCK_DIR / f"{slug}_broll.url.txt"
    if vid_path.exists() and vid_path.stat().st_size > 50_000:
        cached_url = url_marker.read_text(encoding="utf-8").strip() if url_marker.exists() else None
        return vid_path, cached_url, "cached_broll"

    pixabay_key = os.getenv("PIXABAY_API_KEY", "").strip()
    pexels_key = os.getenv("PEXELS_API_KEY", "").strip()
    best_link = None
    provider = None

    if pixabay_key:
        best_link = _fetch_pixabay_video_url(query, pixabay_key)
        if best_link:
            provider = "pixabay_free_video"

    if not best_link and pexels_key:
        params = urllib.parse.urlencode({"query": query, "orientation": "portrait", "per_page": 5})
        req = urllib.request.Request(
            f"https://api.pexels.com/v1/videos/search?{params}",
            headers={"Authorization": pexels_key, "User-Agent": "DominosSocialEngine/1.0"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for video in data.get("videos") or []:
                files = [
                    f for f in (video.get("video_files") or [])
                    if f.get("file_type") == "video/mp4" and f.get("link")
                ]
                portrait_hd = [
                    f for f in files
                    if int(f.get("height") or 0) >= int(f.get("width") or 0)
                    and 720 <= int(f.get("width") or 0) <= 1440
                ]
                candidates = portrait_hd or files
                if candidates:
                    candidates.sort(key=lambda f: int(f.get("width") or 0), reverse=True)
                    best_link = candidates[0]["link"]
                    provider = "pexels_free_video"
                    break
        except Exception as exc:
            print(f"[Pexels] Search failed for '{query}': {exc}")

    if not best_link:
        # Zero-key fallback: fetch a 10s food B-roll clip via yt-dlp and cache locally
        tmp_dl = STOCK_DIR / f"{slug}_broll_tmp.mp4"
        if tmp_dl.exists():
            tmp_dl.unlink()
        try:
            cmd = [
                "yt-dlp",
                "--no-playlist",
                "--match-filter", "duration < 180",
                "--download-sections", "*0:02-0:12",
                "--force-keyframes-at-cuts",
                "-f", "bv*[height<=1080][ext=mp4]/b[height<=1080][ext=mp4]/b",
                "-o", str(tmp_dl),
                f"ytsearch3:{query} food close up",
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
            if res.returncode == 0 and tmp_dl.exists() and tmp_dl.stat().st_size > 50_000:
                tmp_dl.replace(vid_path)
                url_marker.write_text(f"ytsearch:{query}", encoding="utf-8")
                return vid_path, None, "ytdlp_free_broll"
        except Exception as exc:
            print(f"[Stock Video yt-dlp] fallback skipped: {exc}")
        if tmp_dl.exists():
            tmp_dl.unlink()
        return None, None, None

    try:
        dl_req = urllib.request.Request(best_link, headers={"User-Agent": "DominosSocialEngine/1.0"})
        with urllib.request.urlopen(dl_req, timeout=60) as resp:
            vid_path.write_bytes(resp.read())
        url_marker.write_text(best_link, encoding="utf-8")
        return vid_path, best_link, provider
    except Exception as exc:
        print(f"[Stock Video] Download failed: {exc}")
        if vid_path.exists():
            vid_path.unlink()
        return None, None, None


def _paste_rounded_hero(canvas: Image.Image, hero_path: Path, box: tuple[int, int, int, int], radius: int = 28) -> None:
    """Crop hero image cleanly into box (x0, y0, x1, y1) with rounded corners."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    with Image.open(hero_path) as src:
        fitted = ImageOps.fit(src.convert("RGB"), (w, h), method=Image.Resampling.LANCZOS)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w, h], radius=radius, fill=255)
    canvas.paste(fitted, (x0, y0), mask)


def _apply_gradient_overlay(canvas: Image.Image) -> Image.Image:
    """Apply subtle top vignette and smooth lower fade into Domino's Midnight Navy (#032136)."""
    rgba = canvas.convert("RGBA")
    w, h = rgba.size
    overlay = Image.new("RGBA", (w, h), (3, 33, 54, 0))
    ov_draw = ImageDraw.Draw(overlay)
    for y in range(0, min(220, h)):
        alpha = int(165 * (1.0 - y / 220.0))
        ov_draw.line([(0, y), (w, y)], fill=(3, 33, 54, alpha))
    fade_start = int(h * 0.40)
    fade_span = max(120, int(h * 0.23))
    for y in range(fade_start, h):
        t = min(1.0, (y - fade_start) / fade_span)
        alpha = int(255 * (t ** 1.35))
        ov_draw.line([(0, y), (w, y)], fill=(3, 33, 54, alpha))
    return Image.alpha_composite(rgba, overlay).convert("RGB")


def _get_carousel_slide_heroes(offer_hint: str, primary: Path | None) -> list[Path | None]:
    """Return 3 distinct food hero images for carousel slides (primary offer + 2 complementary Domino's visuals)."""
    candidates = [
        STOCK_DIR / "raclette.jpg",
        STOCK_DIR / "duo_deal.jpg",
        STOCK_DIR / "lunch_pizza.jpg",
        STOCK_DIR / "lava_cake.jpg",
    ]
    pool: list[Path] = []
    if primary and primary.exists():
        pool.append(primary)
    for p in candidates:
        if p.exists() and p not in pool:
            pool.append(p)
    if not pool:
        for alt_hint in ("Winter Alpine Raclette", "Swiss Duo Deal", "Chocolate Lava Cake"):
            extra = _get_food_hero_image(alt_hint)
            if extra and extra.exists() and extra not in pool:
                pool.append(extra)
    if not pool:
        return [None, None, None]
    return [pool[0], pool[1 % len(pool)], pool[2 % len(pool)]]


def _draw_dominos_tile_pil(canvas: Image.Image, x: int, y: int) -> None:
    """Draw a tilted red/blue Domino's emblem directly on the poster canvas."""
    tile = Image.new("RGBA", (76, 48), (0, 0, 0, 0))
    td = ImageDraw.Draw(tile)
    td.rounded_rectangle([2, 2, 36, 44], radius=7, fill="#E31837", outline="#FFFFFF", width=2)
    td.ellipse([15, 19, 23, 27], fill="#FFFFFF")
    td.rounded_rectangle([40, 2, 74, 44], radius=7, fill="#006491", outline="#FFFFFF", width=2)
    td.ellipse([47, 11, 55, 19], fill="#FFFFFF")
    td.ellipse([59, 27, 67, 35], fill="#FFFFFF")
    rot = tile.rotate(12, expand=True, resample=Image.Resampling.BICUBIC)
    canvas.paste(rot, (x, y), rot)


def _render_mock_canva_png(
    version: dict,
    out_path: Path,
    hero_img_path: Path | None = None,
    cta_override: str | None = None,
    aspect_ratio: str = "4:5",
) -> None:
    """Render an agency-grade 1080x1080 (1:1) or 1080x1350 (4:5) full-bleed Domino's poster preview PNG."""
    payload = version.get("editable_payload_json") or {}
    fields = payload.get("autofill_fields") or {}
    copy = get_brand_copy(version["language"])
    headline = fields.get("slide_1_headline") or copy["brand_name"]
    raw_offer = fields.get("slide_2_offer") or copy["fresh_oven"]
    offer_title, price_str = _split_offer_and_price(raw_offer)
    cta = cta_override or fields.get("slide_3_cta") or copy["order_cta"]
    footer = fields.get("legal_footer") or ""
    lang = version["language"].upper()

    is_square = (aspect_ratio == "1:1")
    canvas_h = 1080 if is_square else 1350
    hero_h = 620 if is_square else 920

    if hero_img_path and hero_img_path.exists():
        with Image.open(hero_img_path) as src:
            bg = ImageOps.fit(src.convert("RGB"), (1080, hero_h), method=Image.Resampling.LANCZOS)
        img = Image.new("RGB", (1080, canvas_h), color="#032136")
        img.paste(bg, (0, 0))
    else:
        img = Image.new("RGB", (1080, canvas_h), color="#032136")

    img = _apply_gradient_overlay(img)
    draw = ImageDraw.Draw(img)

    bar_y = 555 if is_square else 825
    draw.rectangle([0, bar_y, 540, bar_y + 10], fill="#006491")
    draw.rectangle([540, bar_y, 1080, bar_y + 10], fill="#E31837")

    f_brand = _load_font(FONT_BOLD, 25)
    f_badge_sm = _load_font(FONT_BOLD, 19)
    f_price = _load_font(FONT_BOLD, 54)
    f_tag = _load_font(FONT_BOLD, 22)
    f_title = _load_font(FONT_BOLD, 46 if is_square else 54)
    f_offer = _load_font(FONT_BOLD, 28 if is_square else 30)
    f_cta = _load_font(FONT_BOLD, 28 if is_square else 30)
    f_foot = _load_font(FONT_REG, 18 if is_square else 20)

    # Top-left Domino's Switzerland lockup pill
    draw.rounded_rectangle([48, 46, 465, 122], radius=38, fill="#032136", outline="#FFFFFF", width=2)
    _draw_dominos_tile_pil(img, 62, 53)
    draw = ImageDraw.Draw(img)
    draw.text((156, 70), f"DOMINO'S CH | {lang}", fill="#FFFFFF", font=f_brand)

    # Top-right Red Price Burst badge
    if price_str:
        num = price_str.replace("CHF", "").strip()
        draw.rounded_rectangle([778, 42, 1032, 166], radius=24, fill="#E31837", outline="#FFFFFF", width=3)
        _draw_centered_lines(draw, [copy["only_chf"]], f_badge_sm, 905, 54, 24, (255, 255, 255), shadow=False)
        _draw_centered_lines(draw, [num], f_price, 905, 86, 56, (255, 255, 255), shadow=False)

    if is_square:
        draw.rounded_rectangle([64, 590, 410, 634], radius=22, fill="#006491")
        draw.text((90, 599), copy["deal_tag_sq"], fill="#FFFFFF", font=f_tag)
        y = 652
        for line in textwrap.wrap(headline, width=28)[:2]:
            draw.text((64, y), line, fill="#FFFFFF", font=f_title)
            y += 56
        f_offer_fit = _load_font(FONT_BOLD, 22 if len(offer_title) > 44 else 28)
        y_off = 780 if len(offer_title) <= 58 else 766
        for o_line in textwrap.wrap(offer_title, width=58)[:2]:
            draw.text((64, y_off), o_line, fill="#BAE6FD", font=f_offer_fit)
            y_off += 28
        draw.rounded_rectangle([64, 836, 650, 914], radius=39, fill="#E31837")
        draw.text((104, 859), cta[:30], fill="#FFFFFF", font=f_cta)
        draw.text((860, 860), "dominos.ch", fill="#CBD5E1", font=f_offer)
        y_foot = 948
        for line in textwrap.wrap(footer, width=86)[:3]:
            draw.text((64, y_foot), line, fill="#CBD5E1", font=f_foot)
            y_foot += 24
    else:
        draw.rounded_rectangle([64, 866, 390, 912], radius=23, fill="#006491")
        draw.text((92, 876), copy["deal_tag"], fill="#FFFFFF", font=f_tag)
        y = 934
        for line in textwrap.wrap(headline, width=25)[:2]:
            draw.text((64, y), line, fill="#FFFFFF", font=f_title)
            y += 66
        f_offer_fit = _load_font(FONT_BOLD, 23 if len(offer_title) > 42 else 30)
        y_off = 1084 if len(offer_title) <= 56 else 1072
        for o_line in textwrap.wrap(offer_title, width=56)[:2]:
            draw.text((64, y_off), o_line, fill="#BAE6FD", font=f_offer_fit)
            y_off += 30
        draw.rounded_rectangle([64, 1146, 650, 1228], radius=41, fill="#E31837")
        draw.text((104, 1170), cta[:30], fill="#FFFFFF", font=f_cta)
        draw.text((860, 1172), "dominos.ch", fill="#CBD5E1", font=f_offer)
        y_foot = 1260
        for line in textwrap.wrap(footer, width=82)[:2]:
            draw.text((64, y_foot), line, fill="#CBD5E1", font=f_foot)
            y_foot += 26

    img.save(out_path, format="PNG")


def _render_carousel_slides(
    version: dict,
    slide1_path: Path,
    slide_heroes: list[Path | None] | None = None,
) -> list[str]:
    """Render all 3 carousel slide PNGs with distinct food photography per slide."""
    copy = get_brand_copy(version["language"])
    heroes = list(slide_heroes or [])
    while len(heroes) < 3:
        heroes.append(heroes[0] if heroes else None)
    _render_mock_canva_png(version, slide1_path, hero_img_path=heroes[0], cta_override=copy["swipe_cta"], aspect_ratio="4:5")

    payload = version.get("editable_payload_json") or {}
    fields = payload.get("autofill_fields") or {}
    headline = fields.get("slide_1_headline") or copy["brand_name"]
    raw_offer = fields.get("slide_2_offer") or copy["fresh_oven"]
    offer_title, price_str = _split_offer_and_price(raw_offer)
    cta = fields.get("slide_3_cta") or copy["order_cta"]
    footer = fields.get("legal_footer") or ""
    lang = version["language"].upper()

    f_brand = _load_font(FONT_BOLD, 25)
    f_badge_sm = _load_font(FONT_BOLD, 19)
    f_price = _load_font(FONT_BOLD, 54)
    f_tag = _load_font(FONT_BOLD, 22)
    f_title = _load_font(FONT_BOLD, 48)
    f_offer = _load_font(FONT_BOLD, 30)
    f_cta = _load_font(FONT_BOLD, 32)
    f_foot = _load_font(FONT_REG, 20)

    # Slide 2: Offer Focus with distinct visual #2
    s2_name = slide1_path.stem + "_s2.png"
    s2_path = slide1_path.with_name(s2_name)
    s2 = Image.new("RGB", (1080, 1350), color="#032136")
    d2 = ImageDraw.Draw(s2)
    d2.rounded_rectangle([48, 46, 465, 122], radius=38, fill="#032136", outline="#FFFFFF", width=2)
    _draw_dominos_tile_pil(s2, 62, 53)
    d2 = ImageDraw.Draw(s2)
    d2.text((156, 70), f"DOMINO'S CH | {lang}", fill="#FFFFFF", font=f_brand)
    if heroes[1] and heroes[1].exists():
        _paste_rounded_hero(s2, heroes[1], (64, 160, 1016, 680), radius=30)
    if price_str:
        num = price_str.replace("CHF", "").strip()
        d2.rounded_rectangle([778, 590, 1032, 714], radius=24, fill="#E31837", outline="#FFFFFF", width=3)
        _draw_centered_lines(d2, [copy["only_chf"]], f_badge_sm, 905, 602, 24, (255, 255, 255), shadow=False)
        _draw_centered_lines(d2, [num], f_price, 905, 634, 56, (255, 255, 255), shadow=False)
    d2.rounded_rectangle([64, 735, 450, 785], radius=24, fill="#E31837")
    d2.text((92, 747), copy["fresh_oven"], fill="#FFFFFF", font=f_tag)
    y2 = 820
    for line in textwrap.wrap(offer_title, width=28)[:3]:
        d2.text((64, y2), line, fill="#FFFFFF", font=f_title)
        y2 += 62
    d2.text((64, 1060), headline[:48], fill="#BAE6FD", font=f_offer)
    d2.text((64, 1245), copy["slide2_foot"], fill="#94A3B8", font=f_tag)
    s2.save(s2_path, format="PNG")

    # Slide 3: Domino's Blue CTA + Legal with distinct visual #3
    s3_name = slide1_path.stem + "_s3.png"
    s3_path = slide1_path.with_name(s3_name)
    s3 = Image.new("RGB", (1080, 1350), color="#006491")
    if heroes[2] and heroes[2].exists():
        _paste_rounded_hero(s3, heroes[2], (64, 150, 1016, 600), radius=30)
    d3 = ImageDraw.Draw(s3)
    d3.rectangle([0, 640, 1080, 1350], fill="#032136")
    d3.rectangle([0, 640, 1080, 650], fill="#E31837")
    d3.rounded_rectangle([48, 46, 465, 122], radius=38, fill="#032136", outline="#FFFFFF", width=2)
    _draw_dominos_tile_pil(s3, 62, 53)
    d3 = ImageDraw.Draw(s3)
    d3.text((156, 70), f"DOMINO'S CH | {lang}", fill="#FFFFFF", font=f_brand)
    y3 = 700
    for line in textwrap.wrap(offer_title, width=28)[:2]:
        d3.text((64, y3), line, fill="#FFFFFF", font=f_title)
        y3 += 62
    d3.rounded_rectangle([64, 900, 1016, 1010], radius=45, fill="#E31837")
    d3.text((120, 932), cta[:36], fill="#FFFFFF", font=f_cta)
    d3.text((64, 1055), copy["order_app"], fill="#BAE6FD", font=f_tag)
    yf = 1165
    for line in textwrap.wrap(footer, width=82)[:3]:
        d3.text((64, yf), line, fill="#CBD5E1", font=f_foot)
        yf += 28
    s3.save(s3_path, format="PNG")

    return [f"/media/{slide1_path.name}", f"/media/{s2_name}", f"/media/{s3_name}"]


def _render_single_stream_a_version(cur, v: dict, canva_token: str) -> dict:
    """Render PNG preview(s) and import editable 1:1 / 4:5 PPTX into Canva for one ai_design version."""
    payload = dict(v.get("editable_payload_json") or {})
    fields = payload.get("autofill_fields") or {}
    offer_hint = f"{v['campaign_name']} {fields.get('slide_2_offer', '')}"
    hero_img = _get_food_hero_image(offer_hint)
    is_carousel = (v.get("format") == "carousel")
    aspect_ratio = str(payload.get("aspect_ratio") or ("4:5" if is_carousel else "1:1"))
    payload["aspect_ratio"] = aspect_ratio
    slide_heroes = _get_carousel_slide_heroes(offer_hint, hero_img) if is_carousel else [hero_img]

    filename = f"stream_a_cal{v['calendar_id']}_{v['language']}_v{v['version_number']}.png"
    out_path = MEDIA_DIR / filename
    if is_carousel:
        slides = _render_carousel_slides(v, out_path, slide_heroes=slide_heroes)
        payload["carousel_slides"] = slides
    else:
        _render_mock_canva_png(v, out_path, hero_img_path=hero_img, aspect_ratio=aspect_ratio)
        payload["carousel_slides"] = [f"/media/{filename}"]

    preview_url = f"/media/{filename}"
    source_ref = v["editable_source_ref"]

    if canva_token:
        title = f"{v['campaign_name']} ({v['language'].upper()} v{v['version_number']})"
        design = create_or_autofill_design(
            title,
            fields,
            preview_png_path=out_path,
            hero_img_path=hero_img,
            lang=v["language"],
            is_carousel=is_carousel,
            aspect_ratio=aspect_ratio,
            slide_heroes=slide_heroes,
        )
        if design and design.get("urls", {}).get("edit_url"):
            source_ref = design["urls"]["edit_url"]

    cur.execute(
        "UPDATE content_versions SET preview_media_url = %s, editable_source_ref = %s, editable_payload_json = %s::jsonb WHERE id = %s",
        (preview_url, source_ref, json.dumps(payload), v["id"]),
    )
    return {
        "version_id": v["id"],
        "language": v["language"],
        "aspect_ratio": aspect_ratio,
        "preview_url": preview_url,
        "canva_edit_url": source_ref,
    }


def render_stream_a_designs() -> dict:
    """Stream A: Render PNG previews and import multi-layer editable PPTX designs into Canva."""
    _ensure_media_dir()
    canva_token = get_valid_access_token()
    use_mock = not bool(canva_token)
    rendered: list[dict] = []

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cv.*, cc.campaign_name, cc.format
                FROM content_versions cv
                JOIN content_calendar cc ON cc.id = cv.calendar_id
                WHERE cc.production_stream = 'ai_design'
                  AND cc.validation_status = 'PASSED'
                  AND cv.status != 'SUPERSEDED'
                  AND NOT (cv.status = 'APPROVED' AND cv.preview_media_url IS NOT NULL)
                ORDER BY cv.calendar_id, cv.language
                """
            )
            for v in cur.fetchall():
                rendered.append(_render_single_stream_a_version(cur, v, canva_token))

            cur.execute(
                """
                INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd, metadata)
                VALUES ('canva', 'stream_a_carousel_static_render', %s, %s, 0.0000, %s::jsonb)
                """,
                (use_mock, len(rendered), json.dumps({"files": [r["preview_url"] for r in rendered]})),
            )

    return {"stream": "A_AI_DESIGN", "rendered_count": len(rendered), "is_mock": use_mock, "outputs": rendered}


def _split_subtitle_chunks(vo_script: str, on_screen: list | None, hook: str) -> list[str]:
    """Split spoken voiceover or on-screen lines into 3 readable timed subtitle segments."""
    text = (vo_script or "").strip()
    if not text and isinstance(on_screen, list):
        text = " | ".join(str(x).strip() for x in on_screen if x)
    if not text:
        text = hook
    words = text.split()
    if len(words) <= 6:
        extras = [str(x).strip() for x in (on_screen or []) if str(x).strip()]
        chunks = [text] + extras
        return (chunks + [text, text])[:3]
    step = max(1, (len(words) + 2) // 3)
    chunks = [" ".join(words[i : i + step]) for i in range(0, len(words), step)]
    while len(chunks) < 3:
        chunks.append(chunks[-1])
    return chunks[:3]


def _build_timed_subtitle_filters(tmp_dir: str, chunks: list[str], total_sec: float) -> str:
    """Create 3 evenly-paced TikTok-style lower-third subtitle drawtext filters."""
    seg = max(total_sec / 3.0, 1.5)
    parts: list[str] = []
    for idx, line in enumerate(chunks[:3]):
        t0 = idx * seg
        t1 = (total_sec + 1.0) if idx == 2 else (idx + 1) * seg
        f_sub = _write_wrapped_text(tmp_dir, f"sub_{idx}.txt", line, 30)
        parts.append(
            f"drawtext=fontfile={FONT_BOLD}:textfile={f_sub}:fontcolor=white:fontsize=42:"
            f"box=1:boxcolor=black@0.78:boxborderw=22:"
            f"x=(w-text_w)/2:y=1380:enable='between(t,{t0:.2f},{t1:.2f})'"
        )
    return ",".join(parts)


def _split_viral_subtitle_chunks(vo_script: str, on_screen: list | None, hook: str, max_words: int = 4) -> list[str]:
    """Split spoken voiceover into punchy 3-4 word TikTok/Reels subtitle bursts."""
    text = (vo_script or "").strip()
    if not text and isinstance(on_screen, list):
        text = " | ".join(str(x).strip() for x in on_screen if x)
    if not text:
        text = hook
    words = text.split()
    if len(words) <= max_words:
        return [text]
    chunks: list[str] = []
    idx = 0
    while idx < len(words):
        rem = len(words) - idx
        take = rem if rem <= max_words + 1 else max_words
        chunks.append(" ".join(words[idx : idx + take]))
        idx += take
    return chunks[:7]


def _draw_dominos_tile_rgba(canvas: Image.Image, x: int, y: int) -> None:
    """Draw the tilted Domino's emblem cleanly onto an RGBA overlay canvas."""
    tile = Image.new("RGBA", (76, 48), (0, 0, 0, 0))
    td = ImageDraw.Draw(tile)
    td.rounded_rectangle([2, 2, 36, 44], radius=7, fill=(227, 24, 55, 255), outline=(255, 255, 255, 255), width=2)
    td.ellipse([15, 19, 23, 27], fill=(255, 255, 255, 255))
    td.rounded_rectangle([40, 2, 74, 44], radius=7, fill=(0, 100, 145, 255), outline=(255, 255, 255, 255), width=2)
    td.ellipse([47, 11, 55, 19], fill=(255, 255, 255, 255))
    td.ellipse([59, 27, 67, 35], fill=(255, 255, 255, 255))
    rot = tile.rotate(12, expand=True, resample=Image.Resampling.BICUBIC)
    canvas.paste(rot, (x, y), rot)


def _text_w_h(draw: ImageDraw.ImageDraw, text: str, font) -> tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    return int(bbox[2] - bbox[0]), int(bbox[3] - bbox[1])


def _draw_centered_lines(
    draw: ImageDraw.ImageDraw,
    lines: list[str],
    font,
    cx: int,
    start_y: int,
    line_step: int,
    fill: tuple[int, int, int, int],
    shadow: bool = True,
) -> None:
    y = start_y
    for line in lines:
        w, _ = _text_w_h(draw, line, font)
        x = cx - w // 2
        if shadow:
            draw.text((x + 2, y + 3), line, font=font, fill=(0, 0, 0, 175))
        draw.text((x, y), line, font=font, fill=fill)
        y += line_step


def _render_viral_subtitle_png(chunk: str, out_path: Path, sy0: int = 1345) -> Path:
    """Render one TikTok-style rounded glass subtitle pill with gold keyword highlights."""
    f_sub = _load_font(FONT_BOLD, 44)
    s_img = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
    sd = ImageDraw.Draw(s_img)
    lines = textwrap.wrap(chunk.strip(), width=25)[:2] or [chunk.strip()]
    s_line_h = 54
    max_sw = max(_text_w_h(sd, ln, f_sub)[0] for ln in lines)
    pill_w = min(980, max(320, max_sw + 84))
    pill_h = 44 + len(lines) * s_line_h
    sx0 = 540 - pill_w // 2
    sx1, sy1 = sx0 + pill_w, sy0 + pill_h

    sd.rounded_rectangle([sx0 + 5, sy0 + 7, sx1 + 5, sy1 + 7], radius=24, fill=(0, 0, 0, 150))
    sd.rounded_rectangle([sx0, sy0, sx1, sy1], radius=24, fill=(3, 33, 54, 228), outline=(56, 189, 248, 220), width=2)

    cur_y = sy0 + 20
    for l_idx, ln in enumerate(lines):
        words = ln.split()
        total_w, _ = _text_w_h(sd, ln, f_sub)
        cur_x = 540 - total_w // 2
        space_w, _ = _text_w_h(sd, " ", f_sub)
        for w_idx, word in enumerate(words):
            is_highlight = (l_idx == len(lines) - 1 and w_idx == len(words) - 1) or any(ch.isdigit() for ch in word)
            color = (250, 204, 21, 255) if is_highlight else (255, 255, 255, 255)
            sd.text((cur_x + 2, cur_y + 3), word, font=f_sub, fill=(0, 0, 0, 190))
            sd.text((cur_x, cur_y), word, font=f_sub, fill=color)
            ww, _ = _text_w_h(sd, word, f_sub)
            cur_x += ww + space_w
        cur_y += s_line_h

    s_img.save(out_path, format="PNG")
    return out_path


def _render_stream_b_overlay_pngs(
    tmp_path: Path,
    lang_code: str,
    hook: str,
    offer_title: str,
    price_str: str,
    disc: str,
    chunks: list[str],
) -> tuple[Path, Path, Path, list[Path]]:
    """Generate agency-grade transparent 1080x1920 RGBA overlays for Stream B video."""
    copy = get_brand_copy(lang_code)
    f_brand = _load_font(FONT_BOLD, 25)
    f_badge_sm = _load_font(FONT_BOLD, 19)
    f_price = _load_font(FONT_BOLD, 52)
    f_tag = _load_font(FONT_BOLD, 21)
    f_hook = _load_font(FONT_BOLD, 48)
    f_offer = _load_font(FONT_BOLD, 40)
    f_cta = _load_font(FONT_BOLD, 30)
    f_foot = _load_font(FONT_REG, 21)

    # 1. Persistent Base Overlay (top/bottom gradients + brand pill + price burst + legal footer)
    base = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
    bd = ImageDraw.Draw(base)
    for y in range(0, 260):
        alpha = int(195 * (1.0 - y / 260.0))
        bd.line([(0, y), (1080, y)], fill=(3, 33, 54, alpha))
    for y in range(1360, 1920):
        t = min(1.0, (y - 1360) / 360.0)
        alpha = int(235 * (t ** 1.25))
        bd.line([(0, y), (1080, y)], fill=(3, 33, 54, alpha))

    bd.rounded_rectangle([60, 52, 474, 126], radius=38, fill=(3, 33, 54, 240), outline=(255, 255, 255, 235), width=2)
    _draw_dominos_tile_rgba(base, 74, 59)
    bd = ImageDraw.Draw(base)
    bd.text((168, 76), f"DOMINO'S CH  |  {lang_code}", fill=(255, 255, 255, 255), font=f_brand)

    if price_str:
        num = price_str.replace("CHF", "").strip()
        bd.rounded_rectangle([768, 56, 1020, 180], radius=24, fill=(0, 0, 0, 110))
        bd.rounded_rectangle([762, 50, 1014, 174], radius=24, fill=(227, 24, 55, 245), outline=(255, 255, 255, 255), width=3)
        _draw_centered_lines(bd, [copy["only_chf"]], f_badge_sm, 888, 64, 26, (255, 255, 255, 255), shadow=False)
        _draw_centered_lines(bd, [num], f_price, 888, 98, 56, (255, 255, 255, 255), shadow=True)

    if disc.strip():
        disc_lines = textwrap.wrap(disc.strip()[:120], width=62)[:2]
        bd.rounded_rectangle([60, 1545, 1020, 1637], radius=20, fill=(3, 33, 54, 220), outline=(148, 163, 184, 120), width=1)
        _draw_centered_lines(bd, disc_lines, f_foot, 540, 1563 if len(disc_lines) == 2 else 1577, 28, (226, 232, 240, 255), shadow=False)

    base_path = tmp_path / "ov_base.png"
    base.save(base_path, format="PNG")

    # 2. Hook Card Overlay (0s -> hook_end)
    hook_img = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
    hd = ImageDraw.Draw(hook_img)
    hook_lines = textwrap.wrap(hook, width=22)[:3] or [copy["brand_name"]]
    line_h = 58
    card_h = max(135, 62 + len(hook_lines) * line_h)
    max_lw = max(_text_w_h(hd, ln, f_hook)[0] for ln in hook_lines)
    card_w = min(980, max(540, max_lw + 110))
    x0, y0 = 540 - card_w // 2, 232
    x1, y1 = x0 + card_w, y0 + card_h

    hd.rounded_rectangle([x0 + 6, y0 + 8, x1 + 6, y1 + 8], radius=28, fill=(0, 0, 0, 125))
    hd.rounded_rectangle([x0, y0, x1, y1], radius=28, fill=(227, 24, 55, 238), outline=(255, 255, 255, 220), width=2)
    hd.rounded_rectangle([400, y0 - 20, 680, y0 + 20], radius=20, fill=(0, 100, 145, 255), outline=(255, 255, 255, 230), width=2)
    _draw_centered_lines(hd, [copy["swiss_special"]], f_tag, 540, y0 - 11, 24, (255, 255, 255, 255), shadow=False)
    _draw_centered_lines(hd, hook_lines, f_hook, 540, y0 + 42, line_h, (255, 255, 255, 255), shadow=True)

    hook_path = tmp_path / "ov_hook.png"
    hook_img.save(hook_path, format="PNG")

    # 3. Offer Showcase Card Overlay (offer_start -> end)
    offer_img = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
    od = ImageDraw.Draw(offer_img)
    offer_lines = textwrap.wrap(offer_title, width=26)[:2] or [copy["fresh_oven"]]
    o_line_h = 52
    o_card_h = 148 + len(offer_lines) * o_line_h
    ox0, oy0, ox1, oy1 = 70, 960, 1010, 960 + o_card_h

    od.rounded_rectangle([ox0 + 6, oy0 + 8, ox1 + 6, oy1 + 8], radius=30, fill=(0, 0, 0, 135))
    od.rounded_rectangle([ox0, oy0, ox1, oy1], radius=30, fill=(3, 33, 54, 240), outline=(0, 100, 145, 255), width=3)
    od.rounded_rectangle([395, oy0 - 20, 685, oy0 + 20], radius=20, fill=(227, 24, 55, 255), outline=(255, 255, 255, 235), width=2)
    _draw_centered_lines(od, [copy["deal_tag"]], f_tag, 540, oy0 - 11, 24, (255, 255, 255, 255), shadow=False)
    _draw_centered_lines(od, offer_lines, f_offer, 540, oy0 + 44, o_line_h, (255, 255, 255, 255), shadow=True)
    cta_line = f"{price_str}  •  {copy['order_cta']}" if price_str else copy["order_cta"]
    _draw_centered_lines(od, [cta_line], f_cta, 540, oy0 + 56 + len(offer_lines) * o_line_h, 36, (250, 204, 21, 255), shadow=True)

    offer_path = tmp_path / "ov_offer.png"
    offer_img.save(offer_path, format="PNG")

    sub_paths = [_render_viral_subtitle_png(chunk, tmp_path / f"ov_sub_{idx}.png") for idx, chunk in enumerate(chunks)]
    return base_path, hook_path, offer_path, sub_paths


def _render_mock_ai_video_mp4(
    version: dict,
    out_path: Path,
    hero_img_path: Path | None = None,
    broll_vid_path: Path | None = None,
) -> str:
    """Render an agency-grade 1080x1920 9:16 AI video MP4 over B-roll (or Ken Burns photo) + viral subtitles."""
    payload = version.get("editable_payload_json") or {}
    elements_by_id = {
        el.get("id"): el
        for el in payload.get("elements", [])
        if isinstance(el, dict) and el.get("id")
    }
    hook_el = elements_by_id.get("hook_caption") or {}
    offer_el = elements_by_id.get("offer_callout") or {}
    disc_el = elements_by_id.get("legal_disclaimer") or {}

    lang_copy = get_brand_copy(str(version.get("language") or "en"))
    hook = str(hook_el.get("text") or lang_copy["brand_name"]).replace("\n", " ")
    raw_offer = str(offer_el.get("text") or lang_copy["fresh_oven"]).replace("\n", " - ")
    offer_title, price_str = _split_offer_and_price(raw_offer)
    disc = str(disc_el.get("text") or "").replace("\n", " ")
    vo_script = (version.get("voiceover_script") or version.get("caption") or "").strip()
    lang_code = str(version.get("language") or "en").upper()

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        vo_audio, tts_provider = synthesize_voiceover(vo_script, version["language"], tmp_path)
        has_real_vo = vo_audio is not None
        duration_sec = max(5.5, _probe_duration(vo_audio, default_sec=7.0) + 0.8) if has_real_vo else 6.5

        synced_payload = dict(payload)
        synced_payload["duration"] = round(duration_sec, 2)
        json_path = out_path.with_suffix(".renderscript.json")
        json_path.write_text(json.dumps(synced_payload, indent=2), encoding="utf-8")

        hook_start = max(0.0, float(hook_el.get("time", 0.0) or 0.0))
        hook_dur = max(2.0, float(hook_el.get("duration", min(3.5, duration_sec * 0.5)) or 3.5))
        hook_end = min(duration_sec, hook_start + hook_dur)

        offer_start = min(max(0.5, float(offer_el.get("time", hook_end) or hook_end)), max(0.5, duration_sec - 2.0))
        offer_end = duration_sec + 0.5

        chunks = _split_viral_subtitle_chunks(vo_script, version.get("on_screen_text"), hook)
        base_png, hook_png, offer_png, sub_pngs = _render_stream_b_overlay_pngs(
            tmp_path,
            lang_code=lang_code,
            hook=hook,
            offer_title=offer_title,
            price_str=price_str,
            disc=disc,
            chunks=chunks,
        )

        fps = 24
        total_frames = max(24, int(round(duration_sec * fps)))
        if broll_vid_path and broll_vid_path.exists():
            bg_inputs = ["-stream_loop", "-1", "-t", f"{duration_sec:.2f}", "-i", str(broll_vid_path)]
            bg_prep = (
                f"[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
                f"fps={fps},setsar=1,eq=brightness=-0.08[bg];"
            )
        elif hero_img_path and hero_img_path.exists():
            bg_inputs = ["-i", str(hero_img_path)]
            bg_prep = (
                f"[0:v]scale=1620:2880:force_original_aspect_ratio=increase,crop=1620:2880,"
                f"zoompan=z='min(zoom+0.0011,1.16)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                f"d={total_frames}:s=1080x1920:fps={fps},setsar=1,eq=brightness=-0.08[bg];"
            )
        else:
            bg_inputs = ["-f", "lavfi", "-i", f"color=c=#032136:s=1080x1920:d={duration_sec:.2f}:r={fps}"]
            bg_prep = "[0:v]setsar=1[bg];"

        overlay_inputs = ["-i", str(base_png), "-i", str(hook_png), "-i", str(offer_png)]
        for sp in sub_pngs:
            overlay_inputs.extend(["-i", str(sp)])

        audio_idx = 1 + 3 + len(sub_pngs)
        if has_real_vo:
            audio_inputs = ["-i", str(vo_audio)]
            af = f"[{audio_idx}:a]apad,loudnorm=I=-14:TP=-1.5:LRA=11[aout]"
        else:
            audio_inputs = ["-f", "lavfi", "-i", f"anullsrc=r=24000:cl=mono:d={duration_sec:.2f}"]
            af = f"[{audio_idx}:a]volume=1.0[aout]"

        filter_parts = [
            bg_prep,
            "[bg][1:v]overlay=0:0:repeatlast=1[v1];",
            f"[v1][2:v]overlay=0:0:repeatlast=1:enable='between(t,{hook_start:.2f},{hook_end:.2f})'[v2];",
            f"[v2][3:v]overlay=0:0:repeatlast=1:enable='between(t,{offer_start:.2f},{offer_end:.2f})'[v3];",
        ]
        prev_label = "v3"
        speak_end = max(2.5, duration_sec - 0.6)
        seg_dur = speak_end / max(1, len(sub_pngs))
        for idx, _ in enumerate(sub_pngs):
            in_idx = 4 + idx
            t0 = idx * seg_dur
            t1 = (duration_sec + 0.5) if idx == len(sub_pngs) - 1 else (idx + 1) * seg_dur
            next_label = f"vs{idx}"
            filter_parts.append(
                f"[{prev_label}][{in_idx}:v]overlay=0:0:repeatlast=1:enable='between(t,{t0:.2f},{t1:.2f})'[{next_label}];"
            )
            prev_label = next_label
        filter_parts.append(af)
        filter_complex = "".join(filter_parts)

        cmd = [
            "ffmpeg", "-y",
            *bg_inputs,
            *overlay_inputs,
            *audio_inputs,
            "-filter_complex", filter_complex,
            "-map", f"[{prev_label}]", "-map", "[aout]",
            "-t", f"{duration_sec:.2f}",
            "-c:v", "libx264", "-r", str(fps), "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", "-movflags", "+faststart",
            str(out_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg Stream B failed: {res.stderr[-500:]}")
        return tts_provider


def _render_creatomate_stream_b_mp4(
    version: dict,
    out_path: Path,
    creatomate_key: str,
    hero_img_path: Path | None = None,
) -> tuple[str, dict]:
    """Render Stream B via Creatomate /v2/renders API, muxing local free TTS if running on localhost."""
    payload = version.get("editable_payload_json") or {}
    vo_script = (version.get("voiceover_script") or version.get("caption") or "").strip()

    json_path = out_path.with_suffix(".renderscript.json")
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    public_base = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    use_public_urls = bool(
        public_base
        and public_base.startswith("https://")
        and "localhost" not in public_base
        and "127.0.0.1" not in public_base
    )

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        vo_audio, tts_provider = synthesize_voiceover(vo_script, version["language"], tmp_path)
        duration_sec = max(5.5, _probe_duration(vo_audio, default_sec=7.0) + 0.8) if vo_audio else 7.0

        hero_public_url = None
        vo_public_url = None
        if use_public_urls:
            if hero_img_path and hero_img_path.exists():
                hero_public_url = f"{public_base}/media/stock/{hero_img_path.name}"
            if vo_audio and vo_audio.exists():
                vo_file = MEDIA_DIR / f"{out_path.stem}_vo{vo_audio.suffix}"
                vo_file.write_bytes(vo_audio.read_bytes())
                vo_public_url = f"{public_base}/media/{vo_file.name}"

        raw_creatomate_mp4 = tmp_path / "creatomate_raw.mp4"
        render_info = render_with_creatomate_api(
            payload,
            api_key=creatomate_key,
            out_path=raw_creatomate_mp4,
            duration_sec=duration_sec,
            hero_public_url=hero_public_url,
            vo_public_url=vo_public_url,
            hero_img_path=hero_img_path,
        )

        if not hero_public_url and hero_img_path and hero_img_path.exists():
            # Composite crisp food photography in the middle stage (y=600..1120) between hook & offer cards
            vf_base = (
                f"[0:v]scale=1080:1920:flags=lanczos,setsar=1[cm];"
                f"[1:v]scale=960:520:force_original_aspect_ratio=increase,crop=960:520,setsar=1[food];"
                f"[cm][food]overlay=60:600:shortest=1[v]"
            )
            if vo_audio and vo_audio.exists() and not vo_public_url:
                cmd = [
                    "ffmpeg", "-y",
                    "-i", str(raw_creatomate_mp4),
                    "-loop", "1", "-t", f"{duration_sec:.2f}", "-i", str(hero_img_path),
                    "-i", str(vo_audio),
                    "-filter_complex", vf_base,
                    "-map", "[v]", "-map", "2:a:0",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
                    "-af", "apad,loudnorm=I=-14:TP=-1.5:LRA=11",
                    "-c:a", "aac", "-movflags", "+faststart",
                    "-t", f"{duration_sec:.2f}",
                    str(out_path),
                ]
            else:
                cmd = [
                    "ffmpeg", "-y",
                    "-i", str(raw_creatomate_mp4),
                    "-loop", "1", "-t", f"{duration_sec:.2f}", "-i", str(hero_img_path),
                    "-filter_complex", vf_base,
                    "-map", "[v]", "-map", "0:a?",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
                    "-c:a", "aac", "-movflags", "+faststart",
                    "-t", f"{duration_sec:.2f}",
                    str(out_path),
                ]
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode != 0:
                raise RuntimeError(f"FFmpeg composite after Creatomate failed: {res.stderr[-400:]}")
        elif vo_audio and vo_audio.exists() and not vo_public_url:
            cmd = [
                "ffmpeg", "-y",
                "-i", str(raw_creatomate_mp4),
                "-i", str(vo_audio),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
                "-af", "apad,loudnorm=I=-14:TP=-1.5:LRA=11",
                "-c:a", "aac",
                "-movflags", "+faststart",
                "-t", f"{duration_sec:.2f}",
                str(out_path),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode != 0:
                raise RuntimeError(f"FFmpeg audio mux after Creatomate failed: {res.stderr[-400:]}")
        else:
            cmd = [
                "ffmpeg", "-y",
                "-i", str(raw_creatomate_mp4),
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
                "-c:a", "aac", "-movflags", "+faststart",
                str(out_path),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode != 0:
                out_path.write_bytes(raw_creatomate_mp4.read_bytes())

    return tts_provider, render_info


def _render_single_stream_b_version(
    cur,
    v: dict,
    use_creatomate_cloud: bool,
    creatomate_key: str,
) -> tuple[dict, bool, str, str | None]:
    """Render 1080x1920 AI video MP4 + RenderScript JSON for one ai_video content_version."""
    offer_hint = v.get("campaign_name") or v.get("caption") or ""
    broll_vid, _broll_url, broll_provider = _get_pexels_food_video(offer_hint)
    hero_img = _get_food_hero_image(offer_hint) if (use_creatomate_cloud or not broll_vid) else None
    used_broll = bool(broll_vid)
    broll_source = (broll_provider or "stock_hd_video") if used_broll else "ken_burns_food_photo"

    filename = f"stream_b_cal{v['calendar_id']}_{v['language']}_v{v['version_number']}.mp4"
    out_path = MEDIA_DIR / filename
    source_ref = v["editable_source_ref"]
    render_engine = "ffmpeg_1080p_hd"
    creatomate_url = None
    creatomate_err = None

    if use_creatomate_cloud:
        try:
            tts_provider, cm_info = _render_creatomate_stream_b_mp4(
                v, out_path, creatomate_key, hero_img_path=hero_img
            )
            render_engine = "creatomate_api"
            creatomate_url = cm_info.get("render_url")
            source_ref = f"creatomate://render/{cm_info.get('render_id')}"
        except Exception as exc:
            creatomate_err = f"v{v['id']}: {exc}"
            tts_provider = _render_mock_ai_video_mp4(
                v, out_path, hero_img_path=hero_img, broll_vid_path=broll_vid
            )
    else:
        tts_provider = _render_mock_ai_video_mp4(
            v, out_path, hero_img_path=hero_img, broll_vid_path=broll_vid
        )

    preview_url = f"/media/{filename}"
    cur.execute(
        "UPDATE content_versions SET preview_media_url = %s, editable_source_ref = %s WHERE id = %s",
        (preview_url, source_ref, v["id"]),
    )
    output = {
        "version_id": v["id"],
        "language": v["language"],
        "preview_url": preview_url,
        "render_engine": render_engine,
        "broll_source": broll_source,
        "creatomate_url": creatomate_url,
        "voiceover_provider": tts_provider,
        "renderscript_file": f"/media/{out_path.with_suffix('.renderscript.json').name}",
    }
    return output, used_broll, tts_provider, creatomate_err


def render_stream_b_videos() -> dict:
    """Stream B: Render crisp 1080x1920 AI videos over Pexels B-roll (or Ken Burns photo), or Creatomate cloud if enabled."""
    _ensure_media_dir()
    creatomate_key = os.getenv("CREATOMATE_API_KEY", "").strip()
    use_creatomate_cloud = os.getenv("USE_CREATOMATE_CLOUD", "false").lower() == "true" and bool(creatomate_key)
    has_fal = bool(os.getenv("FAL_KEY", "").strip())
    rendered: list[dict] = []
    tts_chars_by_provider: dict[str, int] = {}
    tts_count_by_provider: dict[str, int] = {}
    creatomate_live_count = 0
    pexels_used_count = 0
    creatomate_errors: list[str] = []

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cv.*, cc.campaign_name
                FROM content_versions cv
                JOIN content_calendar cc ON cc.id = cv.calendar_id
                WHERE cc.production_stream = 'ai_video'
                  AND cc.validation_status = 'PASSED'
                  AND cv.status != 'SUPERSEDED'
                  AND NOT (cv.status = 'APPROVED' AND cv.preview_media_url IS NOT NULL)
                ORDER BY cv.calendar_id, cv.language
                """
            )
            versions = cur.fetchall()

            for v in versions:
                out_item, used_broll, tts_provider, cm_err = _render_single_stream_b_version(
                    cur, v, use_creatomate_cloud, creatomate_key
                )
                if used_broll:
                    pexels_used_count += 1
                if out_item["render_engine"] == "creatomate_api":
                    creatomate_live_count += 1
                if cm_err:
                    creatomate_errors.append(cm_err)
                if tts_provider != "none":
                    tts_count_by_provider[tts_provider] = tts_count_by_provider.get(tts_provider, 0) + 1
                    chars = len((v.get("voiceover_script") or v.get("caption") or "").strip())
                    tts_chars_by_provider[tts_provider] = tts_chars_by_provider.get(tts_provider, 0) + chars
                rendered.append(out_item)

            if pexels_used_count > 0:
                cur.execute(
                    """
                    INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd, metadata)
                    VALUES ('stock_free_video', 'stream_b_hd_broll_search', FALSE, %s, 0.0000, %s::jsonb)
                    """,
                    (pexels_used_count, json.dumps({"videos_with_broll": pexels_used_count})),
                )

            for provider_name, vid_count in tts_count_by_provider.items():
                cur.execute(
                    """
                    INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd, metadata)
                    VALUES (%s, 'stream_b_multilingual_voiceover', FALSE, %s, 0.0000, %s::jsonb)
                    """,
                    (provider_name, tts_chars_by_provider[provider_name], json.dumps({"videos_with_tts": vid_count})),
                )

            if rendered and (has_fal or pexels_used_count == 0):
                cur.execute(
                    """
                    INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd, metadata)
                    VALUES ('fal_ai', 'stream_b_clip_generation', %s, %s, 0.0000, %s::jsonb)
                    """,
                    (not has_fal, len(rendered), json.dumps({"videos": len(rendered), "pexels_used": pexels_used_count})),
                )
            if rendered:
                cm_est = round(creatomate_live_count * 0.04, 4) if creatomate_live_count > 0 else 0.0
                cur.execute(
                    """
                    INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd, metadata)
                    VALUES ('creatomate', 'stream_b_renderscript_mp4', %s, %s, %s, %s::jsonb)
                    """,
                    (
                        creatomate_live_count == 0,
                        creatomate_live_count if creatomate_live_count > 0 else len(rendered),
                        cm_est,
                        json.dumps({"videos": len(rendered), "live_renders": creatomate_live_count, "errors": creatomate_errors}),
                    ),
                )

    return {
        "stream": "B_AI_VIDEO",
        "rendered_count": len(rendered),
        "pexels_videos_used": pexels_used_count,
        "creatomate_live_renders": creatomate_live_count,
        "creatomate_errors": creatomate_errors,
        "voiceover_providers": tts_count_by_provider,
        "is_mock": False if (pexels_used_count > 0 or creatomate_live_count > 0) else True,
        "outputs": rendered,
    }


def _has_audio_stream(video_path: Path) -> bool:
    """Return True if ffprobe finds an audio stream in video_path."""
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "a",
            "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(video_path),
        ],
        capture_output=True,
        text=True,
    )
    return bool(probe.stdout.strip())


def fetch_youtube_employee_sample(youtube_url: str = DEFAULT_YOUTUBE_SAMPLE) -> dict:
    """Download the first 12 seconds of a YouTube video as raw_employee_sample.mp4 for Stream C."""
    _ensure_media_dir()
    raw_clip = MEDIA_DIR / "raw_employee_sample.mp4"
    tmp_clip = MEDIA_DIR / "raw_employee_sample_dl.mp4"
    source_marker = MEDIA_DIR / ".raw_employee_source.txt"
    if tmp_clip.exists():
        tmp_clip.unlink()

    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--download-sections", "*0:00-0:12",
        "--force-keyframes-at-cuts",
        "-f", "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[height<=720]",
        "--merge-output-format", "mp4",
        "-o", str(tmp_clip),
        youtube_url,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if res.returncode != 0 or not tmp_clip.exists():
        raise RuntimeError(f"yt-dlp failed: {(res.stderr or res.stdout)[-400:]}")

    tmp_clip.replace(raw_clip)
    source_marker.write_text(youtube_url.strip(), encoding="utf-8")
    return {
        "status": "downloaded",
        "youtube_url": youtube_url,
        "file": "/media/raw_employee_sample.mp4",
        "size_kb": round(raw_clip.stat().st_size / 1024, 1),
    }


_WHISPER_MODEL = None


def _get_whisper_model():
    """Lazy-load a lightweight CPU faster-whisper model once per worker process."""
    global _WHISPER_MODEL
    if _WHISPER_MODEL is not None:
        return _WHISPER_MODEL
    from faster_whisper import WhisperModel

    model_size = os.getenv("WHISPER_MODEL_SIZE", "base").strip() or "base"
    _WHISPER_MODEL = WhisperModel(model_size, device="cpu", compute_type="int8")
    return _WHISPER_MODEL


def _normalize_whisper_lang(lang: str | None) -> str | None:
    """Normalize Whisper language names ('german', 'french', 'english') to 2-letter codes."""
    if not lang:
        return None
    low = lang.strip().lower()
    mapping = {
        "en": "en", "english": "en",
        "de": "de", "german": "de", "swiss german": "de",
        "fr": "fr", "french": "fr",
    }
    return mapping.get(low, low[:2] if len(low) >= 2 else None)


def _format_srt_timestamp(seconds: float) -> str:
    """Format seconds into SubRip HH:MM:SS,mmm timestamp."""
    total_ms = max(0, int(round(seconds * 1000)))
    hrs, rem = divmod(total_ms, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def _write_srt_file(out_path: Path, entries: list[tuple[float, float, str]]) -> None:
    """Write standard UTF-8 .srt captions file alongside rendered Stream C video."""
    blocks: list[str] = []
    for idx, (t0, t1, text) in enumerate(entries, start=1):
        clean = " ".join((text or "").split())
        if not clean:
            continue
        blocks.append(f"{idx}\n{_format_srt_timestamp(t0)} --> {_format_srt_timestamp(t1)}\n{clean}\n")
    out_path.write_text("\n".join(blocks), encoding="utf-8")


def _transcribe_with_groq_whisper(wav_path: Path) -> tuple[list[dict], str | None]:
    """Call Groq Whisper large-v3-turbo STT API for fast multilingual timestamps."""
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    if not groq_key or not wav_path.exists():
        return [], None

    import uuid
    boundary = f"----DominosBoundary{uuid.uuid4().hex}"
    audio_bytes = wav_path.read_bytes()
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\nwhisper-large-v3-turbo\r\n".encode("utf-8"),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"response_format\"\r\n\r\nverbose_json\r\n".encode("utf-8"),
        (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.wav\"\r\n"
            f"Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8")
        + audio_bytes
        + b"\r\n",
        f"--{boundary}--\r\n".encode("utf-8"),
    ]
    body = b"".join(parts)
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/audio/transcriptions",
        data=body,
        headers={
            "Authorization": f"Bearer {groq_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "DominosSocialEngine/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        detected = _normalize_whisper_lang(data.get("language"))
        raw_segs = data.get("segments") or []
        segments = [
            {
                "start": round(float(s.get("start", 0.0)), 2),
                "end": round(float(s.get("end", 0.0)), 2),
                "text": str(s.get("text") or "").strip(),
            }
            for s in raw_segs
            if str(s.get("text") or "").strip()
        ]
        if not segments and str(data.get("text") or "").strip():
            segments = [{"start": 0.0, "end": 4.0, "text": str(data["text"]).strip()}]
        return segments, detected
    except Exception as exc:
        print(f"[Stream C Groq Whisper] fallback to local faster-whisper: {exc}")
        return [], None


def _transcribe_with_faster_whisper(video_path: Path) -> tuple[list[dict], str | None, str]:
    """Extract audio via FFmpeg and transcribe with Groq Whisper (if key set) or local faster-whisper."""
    if not _has_audio_stream(video_path):
        return [], None, "none"

    with tempfile.TemporaryDirectory() as tmp:
        wav_path = Path(tmp) / "whisper_audio.wav"
        res = subprocess.run(
            ["ffmpeg", "-y", "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", str(wav_path)],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0 or not wav_path.exists() or wav_path.stat().st_size < 1000:
            return [], None, "none"

        groq_segs, groq_lang = _transcribe_with_groq_whisper(wav_path)
        if groq_segs:
            return groq_segs, groq_lang, "groq_whisper"

        try:
            import wave
            import numpy as np

            with wave.open(str(wav_path), "rb") as wf:
                pcm_bytes = wf.readframes(wf.getnframes())
            audio_arr = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
            if audio_arr.size < 1600:
                return [], None, "none"

            model = _get_whisper_model()
            raw_segments, info = model.transcribe(audio_arr, vad_filter=True, beam_size=1)
            segments = [
                {
                    "start": round(float(seg.start), 2),
                    "end": round(float(seg.end), 2),
                    "text": seg.text.strip(),
                }
                for seg in raw_segments
                if seg.text and seg.text.strip()
            ]
            detected = _normalize_whisper_lang(getattr(info, "language", None))
            return segments, detected, "faster_whisper"
        except Exception as exc:
            print(f"[Stream C faster-whisper] Transcription skipped: {exc}")
            return [], None, "none"


def _build_whisper_subtitle_filters(tmp_dir: str, segments: list[dict]) -> str:
    """Create timed FFmpeg drawtext filters directly from faster-whisper transcript segments."""
    parts: list[str] = []
    for idx, seg in enumerate(segments[:40]):
        t0 = max(0.0, float(seg["start"]))
        t1 = max(t0 + 0.4, float(seg["end"]))
        f_sub = _write_wrapped_text(tmp_dir, f"wsub_{idx}.txt", seg["text"], 30)
        parts.append(
            f"drawtext=fontfile={FONT_BOLD}:textfile={f_sub}:fontcolor=white:fontsize=40:"
            f"box=1:boxcolor=black@0.78:boxborderw=20:"
            f"x=(w-text_w)/2:y=1380:enable='between(t,{t0:.2f},{t1:.2f})'"
        )
    return ",".join(parts)


def save_uploaded_employee_video(filename: str, content: bytes, calendar_id: int | None = None) -> dict:
    """Save an uploaded store-team clip (globally or per calendar_id) for Stream C processing."""
    _ensure_media_dir()
    safe_name = Path(filename or "employee_upload.mp4").name
    ext = Path(safe_name).suffix.lower()
    if ext not in (".mp4", ".mov", ".m4v", ".webm", ".mkv"):
        raise ValueError("Unsupported video format. Please upload .mp4, .mov, .m4v, .webm, or .mkv.")
    if len(content) < 1024:
        raise ValueError("Uploaded video file is empty or too small.")

    target_name = f"raw_employee_cal{calendar_id}.mp4" if calendar_id is not None else "raw_employee_sample.mp4"
    marker_name = f".raw_employee_cal{calendar_id}_source.txt" if calendar_id is not None else ".raw_employee_source.txt"
    raw_clip = MEDIA_DIR / target_name
    source_marker = MEDIA_DIR / marker_name

    with tempfile.TemporaryDirectory() as tmp:
        tmp_in = Path(tmp) / f"upload{ext}"
        tmp_out = MEDIA_DIR / f"{Path(target_name).stem}_upload_tmp.mp4"
        tmp_in.write_bytes(content)

        # Normalize container to H.264/AAC MP4 (capped at 45s for fast local trial rendering)
        cmd = [
            "ffmpeg", "-y", "-i", str(tmp_in), "-t", "45",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", "-movflags", "+faststart",
            str(tmp_out),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0 or not tmp_out.exists():
            raise RuntimeError(f"FFmpeg could not read uploaded video: {res.stderr[-400:]}")
        tmp_out.replace(raw_clip)

    source_marker.write_text(f"upload:{safe_name}", encoding="utf-8")
    return {
        "status": "uploaded",
        "filename": safe_name,
        "calendar_id": calendar_id,
        "file": f"/media/{target_name}",
        "size_kb": round(raw_clip.stat().st_size / 1024, 1),
    }


def _render_stream_c_base_overlay(
    tmp_path: Path,
    lang_code: str,
    hook_txt: str,
    offer_txt: str,
    disc_txt: str,
) -> Path:
    """Create Domino's branded RGBA overlay (logo pill, STORE TEAM hook card, disclaimer) for Stream C."""
    copy = get_brand_copy(lang_code)
    f_brand = _load_font(FONT_BOLD, 25)
    f_tag = _load_font(FONT_BOLD, 20)
    f_hook = _load_font(FONT_BOLD, 42)
    f_foot = _load_font(FONT_REG, 20)

    base = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
    bd = ImageDraw.Draw(base)
    for y in range(0, 320):
        alpha = int(190 * (1.0 - y / 320.0))
        bd.line([(0, y), (1080, y)], fill=(3, 33, 54, alpha))
    for y in range(1380, 1920):
        t = min(1.0, (y - 1380) / 360.0)
        alpha = int(230 * (t ** 1.25))
        bd.line([(0, y), (1080, y)], fill=(3, 33, 54, alpha))

    # Top-left Domino's lockup pill
    bd.rounded_rectangle([48, 46, 468, 122], radius=38, fill=(3, 33, 54, 240), outline=(255, 255, 255, 235), width=2)
    _draw_dominos_tile_rgba(base, 62, 53)
    bd = ImageDraw.Draw(base)
    bd.text((156, 70), f"DOMINO'S CH  |  {lang_code}", fill=(255, 255, 255, 255), font=f_brand)

    # Top-right STORE TEAM badge
    bd.rounded_rectangle([750, 52, 1032, 114], radius=31, fill=(0, 100, 145, 240), outline=(255, 255, 255, 230), width=2)
    _draw_centered_lines(bd, [copy["store_pov"]], f_tag, 891, 72, 24, (255, 255, 255, 255), shadow=False)

    # Rounded Hook Card below header
    hook_lines = textwrap.wrap(hook_txt.strip() or "Behind the Scenes", width=26)[:2]
    line_h = 52
    card_h = 54 + len(hook_lines) * line_h
    max_lw = max(_text_w_h(bd, ln, f_hook)[0] for ln in hook_lines)
    card_w = min(980, max(540, max_lw + 96))
    x0, y0 = 540 - card_w // 2, 168
    x1, y1 = x0 + card_w, y0 + card_h

    bd.rounded_rectangle([x0 + 5, y0 + 7, x1 + 5, y1 + 7], radius=26, fill=(0, 0, 0, 130))
    bd.rounded_rectangle([x0, y0, x1, y1], radius=26, fill=(227, 24, 55, 232), outline=(255, 255, 255, 220), width=2)
    _draw_centered_lines(bd, hook_lines, f_hook, 540, y0 + 28, line_h, (255, 255, 255, 255), shadow=True)

    # Footer offer + disclaimer pill safely above player controls
    footer_lines = []
    if offer_txt.strip():
        footer_lines.append(offer_txt.strip()[:72])
    if disc_txt.strip():
        footer_lines.extend(textwrap.wrap(disc_txt.strip()[:110], width=62)[:1])
    if footer_lines:
        bd.rounded_rectangle([60, 1545, 1020, 1637], radius=20, fill=(3, 33, 54, 220), outline=(148, 163, 184, 120), width=1)
        _draw_centered_lines(bd, footer_lines, f_foot, 540, 1563 if len(footer_lines) >= 2 else 1579, 28, (226, 232, 240, 255), shadow=False)

    out_path = tmp_path / "ov_c_base.png"
    base.save(out_path, format="PNG")
    return out_path


def _render_single_stream_c_version(
    cur,
    v: dict,
    raw_clip: Path,
    has_audio: bool,
    duration_sec: float,
    whisper_segments: list[dict],
    detected_lang: str | None,
    stt_provider: str = "faster_whisper",
) -> dict:
    """Render 9:16 Store Team video with Domino's branding, .srt captions, and Whisper/script subtitles."""
    out_name = f"stream_c_cal{v['calendar_id']}_{v['language']}_v{v['version_number']}.mp4"
    out_path = MEDIA_DIR / out_name
    srt_path = out_path.with_suffix(".srt")
    payload = v.get("editable_payload_json") or {}
    hook_txt = payload.get("hook", "Store Team Behind the Scenes")
    offer_txt = payload.get("offer_guardrail", "")
    disc_txt = payload.get("legal_disclaimer", "")
    vo_txt = (v.get("voiceover_script") or v.get("caption") or "").strip()
    lang_code = str(v.get("language") or "en").upper()

    use_whisper = bool(whisper_segments) and (
        not detected_lang or detected_lang == v["language"]
    )
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        base_png = _render_stream_c_base_overlay(tmp_path, lang_code, hook_txt, offer_txt, disc_txt)

        timed_subs: list[tuple[float, float, Path]] = []
        srt_entries: list[tuple[float, float, str]] = []
        if use_whisper:
            sub_source = f"{stt_provider}:{detected_lang}"
            for idx, seg in enumerate(whisper_segments[:30]):
                t0 = max(0.0, float(seg["start"]))
                t1 = max(t0 + 0.5, float(seg["end"]))
                sp = _render_viral_subtitle_png(seg["text"], tmp_path / f"ov_c_sub_{idx}.png")
                timed_subs.append((t0, t1, sp))
                srt_entries.append((t0, t1, seg["text"]))
        else:
            sub_source = "localized_script"
            chunks = _split_viral_subtitle_chunks(vo_txt, v.get("on_screen_text"), hook_txt)
            seg_dur = max(1.0, (duration_sec - 0.5) / max(1, len(chunks)))
            for idx, chunk in enumerate(chunks):
                t0 = idx * seg_dur
                t1 = (duration_sec + 0.5) if idx == len(chunks) - 1 else (idx + 1) * seg_dur
                sp = _render_viral_subtitle_png(chunk, tmp_path / f"ov_c_sub_{idx}.png")
                timed_subs.append((t0, t1, sp))
                srt_entries.append((t0, min(duration_sec, t1), chunk))

        _write_srt_file(srt_path, srt_entries)

        overlay_inputs = ["-i", str(base_png)]
        for _, _, sp in timed_subs:
            overlay_inputs.extend(["-i", str(sp)])

        filter_parts = [
            "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1[bg];",
            "[bg][1:v]overlay=0:0:repeatlast=1[v1];",
        ]
        prev_label = "v1"
        for idx, (t0, t1, _) in enumerate(timed_subs):
            in_idx = 2 + idx
            next_label = f"vs{idx}"
            filter_parts.append(
                f"[{prev_label}][{in_idx}:v]overlay=0:0:repeatlast=1:enable='between(t,{t0:.2f},{t1:.2f})'[{next_label}];"
            )
            prev_label = next_label
        filter_complex = "".join(filter_parts).rstrip(";")

        proc_cmd = [
            "ffmpeg", "-y",
            "-i", str(raw_clip),
            *overlay_inputs,
            "-filter_complex", filter_complex,
            "-map", f"[{prev_label}]",
        ]
        if has_audio:
            proc_cmd.extend(["-map", "0:a", "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-c:a", "aac"])
        else:
            proc_cmd.append("-an")
        proc_cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-movflags", "+faststart", str(out_path)])
        res = subprocess.run(proc_cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg Stream C failed: {res.stderr[-500:]}")

    preview_url = f"/media/{out_name}"
    srt_url = f"/media/{srt_path.name}"
    transcript_txt = " ".join(s["text"] for s in whisper_segments).strip()
    updated_payload = dict(payload)
    if transcript_txt:
        updated_payload["whisper_transcript"] = transcript_txt
        updated_payload["whisper_language"] = detected_lang or "unknown"
    updated_payload["subtitle_source"] = sub_source
    updated_payload["srt_url"] = srt_url
    cur.execute(
        "UPDATE content_versions SET preview_media_url = %s, editable_payload_json = %s::jsonb WHERE id = %s",
        (preview_url, json.dumps(updated_payload), v["id"]),
    )
    return {
        "version_id": v["id"],
        "language": v["language"],
        "preview_url": preview_url,
        "srt_url": srt_url,
        "subtitle_source": sub_source,
    }


def process_employee_sample_video(calendar_id: int | None = None) -> dict:
    """Stream C: Crop raw clip to 9:16, normalize audio, transcribe with Groq/faster-whisper, save .srt, and burn overlays."""
    clip_cache: dict[Path, tuple[bool, float, list[dict], str | None, str, str]] = {}

    def _inspect_clip(cal_id: int | None):
        clip_path, src_label = _ensure_raw_employee_clip(cal_id)
        if clip_path not in clip_cache:
            ha = _has_audio_stream(clip_path)
            dur = _probe_duration(clip_path, default_sec=12.0)
            segs, dlang, stt_prov = _transcribe_with_faster_whisper(clip_path)
            clip_cache[clip_path] = (ha, dur, segs, dlang, src_label, stt_prov)
        return clip_path, clip_cache[clip_path]

    processed_list: list[dict] = []
    with get_conn() as conn:
        with conn.cursor() as cur:
            cal_filter = "AND cc.id = %s" if calendar_id is not None else ""
            params = (calendar_id,) if calendar_id is not None else ()
            cur.execute(
                f"""
                SELECT cv.*
                FROM content_versions cv
                JOIN content_calendar cc ON cc.id = cv.calendar_id
                WHERE cc.production_stream = 'employee_video'
                  AND cc.validation_status = 'PASSED'
                  AND cv.status != 'SUPERSEDED'
                  AND NOT (cv.status = 'APPROVED' AND cv.preview_media_url IS NOT NULL)
                  {cal_filter}
                ORDER BY cv.calendar_id, cv.language
                """,
                params,
            )
            versions = cur.fetchall()
            for v in versions:
                clip_path, (has_audio, duration_sec, whisper_segments, detected_lang, _, stt_prov) = _inspect_clip(v["calendar_id"])
                processed_list.append(
                    _render_single_stream_c_version(
                        cur, v, clip_path, has_audio, duration_sec, whisper_segments, detected_lang, stt_provider=stt_prov
                    )
                )

            for _, (_, dur, segs, dlang, _, stt_prov) in clip_cache.items():
                if segs:
                    svc = stt_prov if stt_prov in ("groq_whisper", "faster_whisper") else "faster_whisper"
                    cur.execute(
                        """
                        INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd, metadata)
                        VALUES (%s, 'stream_c_speech_to_text', FALSE, %s, 0.0000, %s::jsonb)
                        """,
                        (
                            svc,
                            round(dur, 2),
                            json.dumps({"detected_language": dlang, "segments": len(segs), "provider": svc}),
                        ),
                    )

    if not clip_cache:
        clip_path, (has_audio, duration_sec, whisper_segments, detected_lang, used_source, stt_prov) = _inspect_clip(calendar_id)
        transcript_text = " ".join(s["text"] for s in whisper_segments).strip()
    else:
        first_meta = next(iter(clip_cache.values()))
        whisper_segments, detected_lang, used_source, stt_prov = first_meta[2], first_meta[3], first_meta[4], first_meta[5]
        transcript_text = " ".join(s["text"] for s in whisper_segments).strip()

    return {
        "stream": "C_EMPLOYEE_VIDEO",
        "source_clip": used_source,
        "stt_provider": stt_prov,
        "detected_speech_language": detected_lang,
        "whisper_segments_count": len(whisper_segments),
        "whisper_transcript": transcript_text,
        "processed_count": len(processed_list),
        "outputs": processed_list,
    }


def render_single_version_media(version_id: int) -> dict:
    """Re-render PNG/Canva/MP4 media for a single revised content_version (v2, v3, etc.)."""
    _ensure_media_dir()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cv.*, cc.campaign_name, cc.format, cc.production_stream, cc.validation_status
                FROM content_versions cv
                JOIN content_calendar cc ON cc.id = cv.calendar_id
                WHERE cv.id = %s
                """,
                (version_id,),
            )
            v = cur.fetchone()
            if not v or v["validation_status"] != "PASSED":
                return {"rendered": False, "reason": "Version missing or calendar guardrail not PASSED"}

            stream = v["production_stream"]
            if stream == "ai_design":
                canva_token = get_valid_access_token()
                out = _render_single_stream_a_version(cur, v, canva_token)
            elif stream == "ai_video":
                creatomate_key = os.getenv("CREATOMATE_API_KEY", "").strip()
                use_cm = os.getenv("USE_CREATOMATE_CLOUD", "false").lower() == "true" and bool(creatomate_key)
                out, _, _, _ = _render_single_stream_b_version(cur, v, use_cm, creatomate_key)
            else:
                raw_clip, _ = _ensure_raw_employee_clip(v["calendar_id"])
                has_audio = _has_audio_stream(raw_clip)
                duration_sec = _probe_duration(raw_clip, default_sec=12.0)
                whisper_segments, detected_lang, stt_prov = _transcribe_with_faster_whisper(raw_clip)
                out = _render_single_stream_c_version(
                    cur, v, raw_clip, has_audio, duration_sec, whisper_segments, detected_lang, stt_provider=stt_prov
                )

            cur.execute(
                """
                INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd, metadata)
                VALUES ('media_worker', 'v2_revision_media_rerender', FALSE, 1, 0.0000, %s::jsonb)
                """,
                (json.dumps({"version_id": version_id, "stream": stream, "preview_url": out["preview_url"]}),),
            )
            return {"rendered": True, "stream": stream, **out}
