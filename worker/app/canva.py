import base64
import hashlib
import json
import os
import re
import secrets
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from PIL import Image, ImageOps
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import PP_ALIGN
from pptx.util import Inches, Pt
from app.db import get_conn

TOKENS_FILE = Path("/app/media/.canva_tokens.json")
PKCE_STATE: dict[str, str] = {}

DEFAULT_CANVA_SCOPES = "design:content:write design:meta:read"

LOCALIZED_BRAND_COPY = {
    "en": {
        "brand_name": "Domino's Switzerland",
        "only_chf": "ONLY CHF",
        "deal_tag": "DOMINO'S DEAL",
        "deal_tag_sq": "DOMINO'S DEAL (1:1)",
        "swiss_special": "SWISS SPECIAL",
        "swipe_cta": "SWIPE FOR THE DEAL  ->",
        "fresh_oven": "FRESH FROM THE OVEN",
        "slide2_foot": "SLIDE 2 / 3  |  DOMINO'S SWITZERLAND",
        "order_app": "ORDER ONLINE OR IN THE DOMINO'S APP  |  DOMINOS.CH",
        "order_cta": "ORDER AT DOMINOS.CH",
        "store_pov": "STORE TEAM POV",
    },
    "fr": {
        "brand_name": "Domino's Suisse",
        "only_chf": "SEULEMENT CHF",
        "deal_tag": "OFFRE DOMINO'S",
        "deal_tag_sq": "OFFRE DOMINO'S (1:1)",
        "swiss_special": "SPÉCIAL SUISSE",
        "swipe_cta": "GLISSEZ POUR L'OFFRE  ->",
        "fresh_oven": "SORTIE DU FOUR",
        "slide2_foot": "IMAGE 2 / 3  |  DOMINO'S SUISSE",
        "order_app": "COMMANDEZ EN LIGNE OU SUR L'APP  |  DOMINOS.CH",
        "order_cta": "COMMANDER SUR DOMINOS.CH",
        "store_pov": "ÉQUIPE EN MAGASIN",
    },
    "de": {
        "brand_name": "Domino's Schweiz",
        "only_chf": "NUR CHF",
        "deal_tag": "DOMINO'S ANGEBOT",
        "deal_tag_sq": "DOMINO'S ANGEBOT (1:1)",
        "swiss_special": "SCHWEIZER SPEZIAL",
        "swipe_cta": "WISCHEN FÜR DAS ANGEBOT  ->",
        "fresh_oven": "FRISCH AUS DEM OFEN",
        "slide2_foot": "BILD 2 / 3  |  DOMINO'S SCHWEIZ",
        "order_app": "ONLINE ODER IN DER APP BESTELLEN  |  DOMINOS.CH",
        "order_cta": "JETZT BESTELLEN",
        "store_pov": "FILIAL-TEAM POV",
    },
}


def get_brand_copy(lang: str) -> dict:
    """Return localized Domino's Switzerland badge & CTA copy for de/en/fr."""
    return LOCALIZED_BRAND_COPY.get((lang or "en").lower()[:2], LOCALIZED_BRAND_COPY["en"])


def _client_scopes(include_assets: bool = False) -> str:
    custom = os.getenv("CANVA_SCOPES", "").strip()
    if custom:
        return custom
    scopes = DEFAULT_CANVA_SCOPES
    if include_assets:
        scopes += " asset:write asset:read"
    if os.getenv("CANVA_BRAND_TEMPLATE_ID", "").strip():
        scopes += " brandtemplate:content:read brandtemplate:meta:read"
    return scopes


def _client_creds() -> tuple[str, str, str]:
    cid = os.getenv("CANVA_CLIENT_ID", "").strip()
    csec = os.getenv("CANVA_CLIENT_SECRET", "").strip()
    redir = os.getenv("CANVA_REDIRECT_URI", "http://127.0.0.1:8000/api/canva/callback").strip()
    return cid, csec, redir


def build_authorize_url(include_assets: bool = False) -> str:
    """Create a Canva OAuth 2.0 + PKCE authorization URL."""
    cid, csec, redir = _client_creds()
    if not cid or not csec:
        raise RuntimeError("CANVA_CLIENT_ID and CANVA_CLIENT_SECRET must be set in .env")

    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode("ascii")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(24)
    PKCE_STATE[state] = verifier
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO oauth_tokens (provider, access_token, scope, expires_at, updated_at)
                    VALUES (%s, %s, %s, %s, NOW())
                    ON CONFLICT (provider) DO UPDATE SET access_token = EXCLUDED.access_token, updated_at = NOW()
                    """,
                    (f"canva_pkce:{state}", verifier, _client_scopes(include_assets=include_assets), time.time() + 900),
                )
    except Exception:
        pass

    params = urllib.parse.urlencode(
        {
            "client_id": cid,
            "redirect_uri": redir,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "scope": _client_scopes(include_assets=include_assets),
            "state": state,
        }
    )
    return f"https://www.canva.com/api/oauth/authorize?{params}"


def _save_tokens(tokens: dict) -> None:
    """Persist Canva OAuth tokens in Postgres oauth_tokens and mirror to disk as backup."""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO oauth_tokens (provider, access_token, refresh_token, scope, expires_at, raw_json, updated_at)
                    VALUES ('canva', %s, %s, %s, %s, %s::jsonb, NOW())
                    ON CONFLICT (provider) DO UPDATE SET
                        access_token = EXCLUDED.access_token,
                        refresh_token = COALESCE(EXCLUDED.refresh_token, oauth_tokens.refresh_token),
                        scope = COALESCE(NULLIF(EXCLUDED.scope, ''), oauth_tokens.scope),
                        expires_at = EXCLUDED.expires_at,
                        raw_json = EXCLUDED.raw_json,
                        updated_at = NOW()
                    """,
                    (
                        tokens.get("access_token", ""),
                        tokens.get("refresh_token"),
                        tokens.get("scope", ""),
                        float(tokens.get("expires_at") or 0),
                        json.dumps(tokens),
                    ),
                )
    except Exception as exc:
        print(f"[Canva] DB token save skipped: {exc}")

    try:
        TOKENS_FILE.parent.mkdir(parents=True, exist_ok=True)
        TOKENS_FILE.write_text(json.dumps(tokens, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"[Canva] File token backup skipped: {exc}")


def _load_tokens() -> dict | None:
    """Load Canva OAuth tokens from Postgres first, migrating from disk file if present."""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT access_token, refresh_token, scope, expires_at, raw_json FROM oauth_tokens WHERE provider = 'canva'"
                )
                row = cur.fetchone()
                if row and row.get("access_token"):
                    raw = dict(row.get("raw_json") or {})
                    raw["access_token"] = row["access_token"]
                    if row.get("refresh_token"):
                        raw["refresh_token"] = row["refresh_token"]
                    if row.get("scope"):
                        raw["scope"] = row["scope"]
                    if row.get("expires_at") is not None:
                        raw["expires_at"] = float(row["expires_at"])
                    return raw
    except Exception as exc:
        print(f"[Canva] DB token load fallback to file: {exc}")

    if TOKENS_FILE.exists():
        tokens = json.loads(TOKENS_FILE.read_text(encoding="utf-8"))
        if tokens.get("access_token"):
            _save_tokens(tokens)
            return tokens
    return None


def _token_request(form_data: dict) -> dict:
    cid, csec, _ = _client_creds()
    basic = base64.b64encode(f"{cid}:{csec}".encode("utf-8")).decode("ascii")
    body = urllib.parse.urlencode(form_data).encode("utf-8")
    req = urllib.request.Request(
        "https://api.canva.com/rest/v1/oauth/token",
        data=body,
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            tokens = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Canva OAuth HTTP {exc.code}: {err}") from exc

    tokens["expires_at"] = time.time() + int(tokens.get("expires_in", 14400)) - 60
    _save_tokens(tokens)
    return tokens


def exchange_code_for_tokens(code: str, state: str) -> dict:
    """Exchange OAuth authorization code + PKCE verifier for access & refresh tokens."""
    verifier = PKCE_STATE.pop(state, None)
    requested_scope = ""
    if not verifier:
        try:
            with get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM oauth_tokens WHERE provider = %s RETURNING access_token, scope", (f"canva_pkce:{state}",))
                    row = cur.fetchone()
                    if row:
                        verifier = row["access_token"]
                        requested_scope = row.get("scope") or ""
        except Exception:
            pass
    if not verifier:
        raise RuntimeError("Invalid or expired OAuth state. Start again from /api/canva/login.")
    _, _, redir = _client_creds()
    tokens = _token_request(
        {
            "grant_type": "authorization_code",
            "code_verifier": verifier,
            "code": code,
            "redirect_uri": redir,
        }
    )
    if requested_scope and not tokens.get("scope"):
        tokens["scope"] = requested_scope
        _save_tokens(tokens)
    return tokens


def get_valid_access_token() -> str:
    """Return a valid Canva Bearer token from env or DB/file token store (auto-refreshing if expired)."""
    env_tok = os.getenv("CANVA_ACCESS_TOKEN", "").strip()
    if env_tok:
        return env_tok
    tokens = _load_tokens()
    if not tokens:
        return ""
    if time.time() >= float(tokens.get("expires_at", 0)) and tokens.get("refresh_token"):
        prev_scope = tokens.get("scope", "")
        tokens = _token_request(
            {
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
            }
        )
        if prev_scope and not tokens.get("scope"):
            tokens["scope"] = prev_scope
            _save_tokens(tokens)
    return tokens.get("access_token", "")


def _canva_json(method: str, path: str, token: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Authorization": f"Bearer {token}"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"https://api.canva.com/rest/v1{path}",
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Canva API {method} {path} HTTP {exc.code}: {err}") from exc


def list_brand_templates(token: str) -> list[dict]:
    """List brand templates accessible to the connected Canva account."""
    res = _canva_json("GET", "/brand-templates", token)
    return res.get("items", [])


def get_granted_scopes() -> list[str]:
    """Return granted OAuth scopes from DB or disk Canva token store."""
    tokens = _load_tokens()
    if not tokens:
        return []
    return [s for s in str(tokens.get("scope", "")).split() if s]


def upload_png_asset(token: str, png_path: Path, display_name: str) -> str | None:
    """Upload a PNG file via Canva Asset Uploads API and return asset_id when complete."""
    name_b64 = base64.b64encode(display_name.encode("utf-8")).decode("ascii")
    req = urllib.request.Request(
        "https://api.canva.com/rest/v1/asset-uploads",
        data=png_path.read_bytes(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/octet-stream",
            "Asset-Upload-Metadata": json.dumps({"name_base64": name_b64}),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            job = json.loads(resp.read().decode("utf-8")).get("job", {})
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Canva asset upload HTTP {exc.code}: {err}") from exc

    job_id = job.get("id")
    if not job_id:
        return None
    for _ in range(15):
        st = _canva_json("GET", f"/asset-uploads/{job_id}", token).get("job", {})
        if st.get("status") == "success":
            return (st.get("asset") or {}).get("id")
        if st.get("status") == "failed":
            raise RuntimeError(f"Canva asset upload failed: {st.get('error')}")
        time.sleep(1)
    return None


def _add_rect(slide, left: float, top: float, width: float, height: float, hex_rgb: tuple[int, int, int], rounded: bool = False):
    shape_type = MSO_SHAPE.ROUNDED_RECTANGLE if rounded else MSO_SHAPE.RECTANGLE
    shape = slide.shapes.add_shape(shape_type, Inches(left), Inches(top), Inches(width), Inches(height))
    shape.fill.solid()
    shape.fill.fore_color.rgb = RGBColor(*hex_rgb)
    shape.line.fill.background()
    return shape


def _add_textbox(
    slide,
    left: float,
    top: float,
    width: float,
    height: float,
    text: str,
    font_size: int,
    hex_rgb: tuple[int, int, int],
    bold: bool = False,
    align=PP_ALIGN.LEFT,
):
    tb = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
    tf = tb.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    p.alignment = align
    run = p.add_run()
    run.text = text
    run.font.size = Pt(font_size)
    run.font.bold = bold
    run.font.name = "Arial"
    run.font.color.rgb = RGBColor(*hex_rgb)
    return tb


def _split_offer_and_price(offer_raw: str) -> tuple[str, str]:
    """Extract CHF price badge (e.g. 'CHF 29.90') and clean offer title without noisy nested parens."""
    m = re.search(r"(CHF\s*\d+(?:\.\d{2})?)", offer_raw, flags=re.IGNORECASE)
    price_str = m.group(1).upper().replace("  ", " ") if m else ""
    clean = re.sub(r"\(\s*CHF\s*\d+(?:\.\d{2})?\s*\)", "", offer_raw, flags=re.IGNORECASE).strip()
    clean = re.sub(r"(?:[-|]\s*)?CHF\s*\d+(?:\.\d{2})?", "", clean, flags=re.IGNORECASE).strip()
    clean = re.sub(r"\s+", " ", clean).strip(" -|")
    return clean or offer_raw, price_str


def _crop_temp_photo(hero_path: Path, box_w_in: float, box_h_in: float, out_path: Path) -> Path:
    """Center-crop hero photography to exact PPTX box aspect ratio so Canva never stretches it."""
    px_w = max(400, int(box_w_in * 110))
    px_h = max(400, int(box_h_in * 110))
    with Image.open(hero_path) as src:
        fitted = ImageOps.fit(src.convert("RGB"), (px_w, px_h), method=Image.Resampling.LANCZOS)
        fitted.save(out_path, format="JPEG", quality=92)
    return out_path


def _add_dominos_badge(slide, left: float, top: float, lang: str) -> None:
    """Place a crisp native Domino's tile mark + Switzerland lockup built from separate editable shapes."""
    navy = (3, 33, 54)
    red = (227, 24, 55)
    blue = (0, 100, 145)
    white = (255, 255, 255)

    pill = _add_rect(slide, left, top, 4.35, 0.78, navy, rounded=True)
    pill.line.color.rgb = RGBColor(255, 255, 255)
    pill.line.width = Pt(1.2)

    # Tilted red & blue domino mini-tiles
    t1 = _add_rect(slide, left + 0.16, top + 0.14, 0.25, 0.50, red, rounded=True)
    t1.rotation = -12
    t2 = _add_rect(slide, left + 0.43, top + 0.14, 0.25, 0.50, blue, rounded=True)
    t2.rotation = -12
    _add_textbox(slide, left + 0.78, top + 0.16, 3.45, 0.48, f"DOMINO'S CH  |  {lang.upper()}", 15, white, bold=True)


def _add_price_burst(slide, left: float, top: float, price_str: str, lang: str = "en") -> None:
    """Add a punchy Domino's Red CHF price tag."""
    if not price_str:
        return
    copy = get_brand_copy(lang)
    red = (227, 24, 55)
    white = (255, 255, 255)
    badge = _add_rect(slide, left, top, 2.55, 1.25, red, rounded=True)
    badge.line.color.rgb = RGBColor(255, 255, 255)
    badge.line.width = Pt(2)
    num = price_str.replace("CHF", "").strip()
    _add_textbox(slide, left + 0.15, top + 0.10, 2.25, 0.36, copy["only_chf"], 12, white, bold=True, align=PP_ALIGN.CENTER)
    _add_textbox(slide, left + 0.10, top + 0.42, 2.35, 0.72, num, 34, white, bold=True, align=PP_ALIGN.CENTER)


def build_editable_pptx(
    pptx_path: Path,
    autofill_fields: dict,
    lang: str,
    is_carousel: bool = False,
    hero_img_path: Path | None = None,
    aspect_ratio: str = "4:5",
    slide_heroes: list[Path | None] | None = None,
) -> Path:
    """Build a multi-layer agency-grade 1:1 or 4:5 PPTX (editable text, shapes, badge, distinct photos) for Canva import."""
    is_square = (aspect_ratio == "1:1" and not is_carousel)
    prs = Presentation()
    prs.slide_width = Inches(11.25)
    prs.slide_height = Inches(11.25 if is_square else 14.0625)
    blank_layout = prs.slide_layouts[6]

    midnight = (3, 33, 54)
    blue = (0, 100, 145)
    red = (227, 24, 55)
    white = (255, 255, 255)
    ice = (186, 230, 253)
    muted = (203, 213, 225)

    copy = get_brand_copy(lang)
    headline = str(autofill_fields.get("slide_1_headline") or copy["brand_name"]).strip()
    raw_offer = str(autofill_fields.get("slide_2_offer") or copy["fresh_oven"]).strip()
    offer_title, price_str = _split_offer_and_price(raw_offer)
    cta = str(autofill_fields.get("slide_3_cta") or copy["order_cta"]).strip()
    footer = str(autofill_fields.get("legal_footer") or "").strip()

    heroes = list(slide_heroes or [])
    while len(heroes) < 3:
        heroes.append(hero_img_path)

    with tempfile.TemporaryDirectory() as crop_tmp:
        def _crop_or_none(p: Path | None, w_in: float, h_in: float, name: str) -> Path | None:
            if p and p.exists():
                return _crop_temp_photo(p, w_in, h_in, Path(crop_tmp) / name)
            return None

        if is_carousel:
            tall_crop = _crop_or_none(heroes[0], 11.25, 9.6, "s1_tall.jpg")
            s2_crop = _crop_or_none(heroes[1], 9.85, 5.2, "s2_card.jpg")
            s3_crop = _crop_or_none(heroes[2], 9.85, 4.7, "s3_card.jpg")

            # Slide 1: Full-bleed Photography + Dark Editorial Hook Band
            s1 = prs.slides.add_slide(blank_layout)
            _add_rect(s1, 0, 0, 11.25, 14.0625, midnight)
            if tall_crop:
                s1.shapes.add_picture(str(tall_crop), Inches(0), Inches(0), width=Inches(11.25), height=Inches(9.6))
            _add_rect(s1, 0, 8.55, 11.25, 5.5125, midnight)
            _add_rect(s1, 0, 8.55, 5.625, 0.10, blue)
            _add_rect(s1, 5.625, 8.55, 5.625, 0.10, red)
            _add_dominos_badge(s1, 0.55, 0.55, lang)
            _add_price_burst(s1, 8.15, 0.50, price_str, lang=lang)
            _add_rect(s1, 0.70, 9.05, 3.30, 0.48, blue, rounded=True)
            _add_textbox(s1, 0.80, 9.13, 3.10, 0.34, copy["swiss_special"], 13, white, bold=True, align=PP_ALIGN.CENTER)
            _add_textbox(s1, 0.70, 9.72, 9.85, 2.35, headline, 42, white, bold=True)
            _add_rect(s1, 0.70, 12.35, 4.85, 0.88, red, rounded=True)
            _add_textbox(s1, 0.85, 12.56, 4.55, 0.50, copy["swipe_cta"], 19, white, bold=True, align=PP_ALIGN.CENTER)

            # Slide 2: Verified Deal Showcase + Distinct Visual
            s2 = prs.slides.add_slide(blank_layout)
            _add_rect(s2, 0, 0, 11.25, 14.0625, midnight)
            if s2_crop:
                s2.shapes.add_picture(str(s2_crop), Inches(0.70), Inches(1.55), width=Inches(9.85), height=Inches(5.2))
            _add_dominos_badge(s2, 0.55, 0.50, lang)
            _add_price_burst(s2, 8.05, 5.95, price_str, lang=lang)
            _add_rect(s2, 0.70, 7.25, 3.65, 0.50, red, rounded=True)
            _add_textbox(s2, 0.85, 7.34, 3.35, 0.34, copy["fresh_oven"], 13, white, bold=True, align=PP_ALIGN.CENTER)
            _add_textbox(s2, 0.70, 8.05, 9.85, 2.20, offer_title, 36, white, bold=True)
            _add_textbox(s2, 0.70, 10.45, 9.85, 1.40, headline, 24, ice)

            # Slide 3: Bold Domino's Blue Finale + CTA + Legal
            s3 = prs.slides.add_slide(blank_layout)
            _add_rect(s3, 0, 0, 11.25, 14.0625, blue)
            if s3_crop:
                s3.shapes.add_picture(str(s3_crop), Inches(0.70), Inches(1.50), width=Inches(9.85), height=Inches(4.7))
            _add_rect(s3, 0, 6.60, 11.25, 7.4625, midnight)
            _add_rect(s3, 0, 6.60, 11.25, 0.10, red)
            _add_dominos_badge(s3, 0.55, 0.50, lang)
            _add_textbox(s3, 0.75, 7.25, 9.75, 2.00, offer_title, 34, white, bold=True)
            _add_rect(s3, 0.75, 9.55, 9.75, 1.15, red, rounded=True)
            _add_textbox(s3, 0.95, 9.82, 9.35, 0.68, cta, 26, white, bold=True, align=PP_ALIGN.CENTER)
            _add_textbox(s3, 0.75, 11.05, 9.75, 0.55, copy["order_app"], 15, ice, bold=True, align=PP_ALIGN.CENTER)
            _add_textbox(s3, 0.75, 12.15, 9.75, 1.50, footer, 13, muted)
        elif is_square:
            sq_crop = _crop_or_none(heroes[0], 11.25, 6.20, "sq_hero.jpg")
            s = prs.slides.add_slide(blank_layout)
            _add_rect(s, 0, 0, 11.25, 11.25, midnight)
            if sq_crop:
                s.shapes.add_picture(str(sq_crop), Inches(0), Inches(0), width=Inches(11.25), height=Inches(6.20))
            _add_rect(s, 0, 5.65, 11.25, 5.60, midnight)
            _add_rect(s, 0, 5.65, 5.625, 0.09, blue)
            _add_rect(s, 5.625, 5.65, 5.625, 0.09, red)

            _add_dominos_badge(s, 0.50, 0.45, lang)
            _add_price_burst(s, 8.20, 0.40, price_str, lang=lang)

            _add_rect(s, 0.65, 5.95, 3.40, 0.42, blue, rounded=True)
            _add_textbox(s, 0.75, 6.02, 3.20, 0.30, copy["deal_tag_sq"], 12, white, bold=True, align=PP_ALIGN.CENTER)

            _add_textbox(s, 0.65, 6.50, 9.95, 1.45, headline, 34, white, bold=True)
            _add_textbox(s, 0.65, 8.00, 9.95, 0.70, offer_title, 20, ice, bold=True)

            _add_rect(s, 0.65, 8.85, 6.20, 0.85, red, rounded=True)
            _add_textbox(s, 0.80, 9.04, 5.90, 0.50, cta, 21, white, bold=True, align=PP_ALIGN.CENTER)
            _add_textbox(s, 7.20, 9.08, 3.40, 0.42, "dominos.ch", 19, muted, bold=True, align=PP_ALIGN.RIGHT)

            _add_textbox(s, 0.65, 9.95, 9.95, 1.05, footer, 11, muted)
        else:
            full_crop = _crop_or_none(heroes[0], 11.25, 8.6, "hero.jpg")
            # Static Post (4:5 Portrait): Agency-Grade Full-Bleed Photography + Dark Navy Editorial Overlay
            s = prs.slides.add_slide(blank_layout)
            _add_rect(s, 0, 0, 11.25, 14.0625, midnight)
            if full_crop:
                s.shapes.add_picture(str(full_crop), Inches(0), Inches(0), width=Inches(11.25), height=Inches(8.6))
            _add_rect(s, 0, 7.75, 11.25, 6.3125, midnight)
            _add_rect(s, 0, 7.75, 5.625, 0.10, blue)
            _add_rect(s, 5.625, 7.75, 5.625, 0.10, red)

            _add_dominos_badge(s, 0.55, 0.50, lang)
            _add_price_burst(s, 8.15, 0.45, price_str, lang=lang)

            _add_rect(s, 0.70, 8.15, 3.40, 0.46, blue, rounded=True)
            _add_textbox(s, 0.80, 8.23, 3.20, 0.32, copy["deal_tag"], 13, white, bold=True, align=PP_ALIGN.CENTER)

            _add_textbox(s, 0.70, 8.75, 9.85, 1.65, headline, 38, white, bold=True)
            _add_textbox(s, 0.70, 10.42, 9.85, 0.90, offer_title, 21, ice, bold=True)

            _add_rect(s, 0.70, 11.45, 6.20, 0.95, red, rounded=True)
            _add_textbox(s, 0.85, 11.66, 5.90, 0.56, cta, 22, white, bold=True, align=PP_ALIGN.CENTER)
            _add_textbox(s, 7.20, 11.72, 3.35, 0.45, "dominos.ch", 20, muted, bold=True, align=PP_ALIGN.RIGHT)

            _add_textbox(s, 0.70, 12.68, 9.85, 1.15, footer, 12, muted)

    prs.save(str(pptx_path))
    return pptx_path


def import_pptx_to_canva(token: str, pptx_path: Path, title: str) -> dict | None:
    """Import a multi-layer .pptx file into Canva so every text, shape, and photo stays editable."""
    title_b64 = base64.b64encode(title[:200].encode("utf-8")).decode("ascii")
    meta = json.dumps(
        {
            "title_base64": title_b64,
            "mime_type": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        }
    )
    req = urllib.request.Request(
        "https://api.canva.com/rest/v1/imports",
        data=pptx_path.read_bytes(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/octet-stream",
            "Import-Metadata": meta,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            job = json.loads(resp.read().decode("utf-8")).get("job", {})
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Canva PPTX import HTTP {exc.code}: {err}") from exc

    job_id = job.get("id")
    if not job_id:
        return None
    for _ in range(25):
        st = _canva_json("GET", f"/imports/{job_id}", token).get("job", {})
        if st.get("status") == "success":
            designs = (st.get("result") or {}).get("designs") or []
            return designs[0] if designs else None
        if st.get("status") == "failed":
            raise RuntimeError(f"Canva PPTX import failed: {st.get('error')}")
        time.sleep(1)
    return None


def create_or_autofill_design(
    title: str,
    autofill_fields: dict,
    preview_png_path: Path | None = None,
    hero_img_path: Path | None = None,
    lang: str = "en",
    is_carousel: bool = False,
    aspect_ratio: str = "4:5",
    slide_heroes: list[Path | None] | None = None,
) -> dict | None:
    """Use Brand Template Autofill if set, else import multi-layer editable PPTX into Canva."""
    token = get_valid_access_token()
    if not token:
        return None

    template_id = os.getenv("CANVA_BRAND_TEMPLATE_ID", "").strip()
    if template_id:
        data_map = {k: {"type": "text", "text": str(v)} for k, v in autofill_fields.items() if v}
        job = _canva_json(
            "POST",
            "/autofills",
            token,
            {"brand_template_id": template_id, "title": title, "data": data_map},
        ).get("job", {})
        job_id = job.get("id")
        for _ in range(15):
            status_res = _canva_json("GET", f"/autofills/{job_id}", token).get("job", {})
            if status_res.get("status") == "success":
                return status_res["result"]["design"]
            if status_res.get("status") == "failed":
                raise RuntimeError(f"Canva autofill failed: {status_res.get('error')}")
            time.sleep(1)
        raise RuntimeError("Canva autofill job timed out")

    # Import a real multi-layer PPTX so Canva opens separate editable text boxes, shapes, and food photos
    try:
        with tempfile.TemporaryDirectory() as tmp:
            pptx_file = Path(tmp) / "dominos_design.pptx"
            build_editable_pptx(
                pptx_file,
                autofill_fields=autofill_fields,
                lang=lang,
                is_carousel=is_carousel,
                hero_img_path=hero_img_path,
                aspect_ratio=aspect_ratio,
                slide_heroes=slide_heroes,
            )
            imported = import_pptx_to_canva(token, pptx_file, title)
            if imported:
                return imported
    except Exception as exc:
        print(f"[Canva] PPTX import failed, falling back to /designs: {exc}")

    w_px, h_px = (1080, 1080) if (aspect_ratio == "1:1" and not is_carousel) else (1080, 1350)
    payload: dict = {
        "design_type": {"type": "custom", "width": w_px, "height": h_px},
        "title": title,
    }
    if preview_png_path and preview_png_path.exists() and "asset:write" in get_granted_scopes():
        asset_id = upload_png_asset(token, preview_png_path, preview_png_path.name)
        if asset_id:
            payload["asset_id"] = asset_id

    res = _canva_json("POST", "/designs", token, payload)
    return res.get("design")
