import json
import re
import unicodedata
from datetime import date, timedelta
from typing import Optional
from pydantic import BaseModel

from app.creatomate import RenderScriptRequest, build_creatomate_renderscript
from app.db import get_conn
from app.llm import chat_json_with_model, is_llm_configured
from app.validators import GuardrailValidationRequest, validate_guardrail


class BuildCalendarRequest(BaseModel):
    start_date: Optional[date] = None
    include_blocker_test: bool = True


def _map_stream_to_calendar(stream: str) -> tuple[str, str]:
    """Map recommendation production_stream to (calendar_format, calendar_stream)."""
    mapping = {
        "static_post": ("static", "ai_design"),
        "carousel": ("carousel", "ai_design"),
        "ai_video": ("tiktok_video", "ai_video"),
        "employee_video": ("reel", "employee_video"),
    }
    return mapping.get(stream, ("static", "ai_design"))


def _editable_source_type(cal_stream: str) -> str:
    """Return the editable source enum for content_versions."""
    return {
        "ai_design": "CANVA_DESIGN",
        "ai_video": "CREATOMATE_RENDERSCRIPT",
        "employee_video": "EMPLOYEE_FILMING_BRIEF",
    }[cal_stream]


def _choose_guardrail_code(
    rec: dict,
    fallback_idx: int,
    used_codes: set[str] | None = None,
    active_offers: list[dict] | None = None,
    cal_stream: str = "",
) -> str:
    """Dynamically pick a valid active offer from brand_guardrails while matching Stream C to pizza offers."""
    text = f"{rec.get('idea_summary', '')} {rec.get('hook', '')} {rec.get('creative_brief', '')}".lower()
    used = used_codes if used_codes is not None else set()

    if active_offers:
        pool = active_offers
        if cal_stream == "employee_video":
            pizza_pool = [
                o for o in active_offers
                if not any(k in f"{o['product_code']} {o.get('product_name', '')}".lower() for k in ("lava", "cake", "dessert", "sweet"))
            ]
            if pizza_pool:
                pool = pizza_pool

        scored: list[tuple[int, str]] = []
        for idx, off in enumerate(pool):
            code = off["product_code"]
            haystack = f"{code} {off.get('product_name', '')} {off.get('promo_terms', '')}".lower()
            tokens = {t.strip(".,()[]/:;-") for t in haystack.split() if len(t.strip(".,()[]/:;-")) >= 3}
            score = sum(2 for tok in tokens if tok in text)
            if "lava" in code.lower() and any(k in text for k in ("dessert", "sweet", "chocolate", "cake", "dip")):
                score += 3
            if "lunch" in code.lower() and any(k in text for k in ("monday", "diet", "midday", "office", "takeaway", "pizza")):
                score += 3
            if "raclette" in code.lower() and any(k in text for k in ("winter", "cheese", "alpine", "crust", "oven")):
                score += 3
            if "duo" in code.lower() and any(k in text for k in ("friend", "team", "box", "crew", "share", "family")):
                score += 3
            scored.append((score, code))
        scored.sort(key=lambda x: x[0], reverse=True)
        for score, code in scored:
            if score > 0 and code not in used:
                used.add(code)
                return code
        for offset in range(len(pool)):
            cand = pool[(fallback_idx + offset) % len(pool)]["product_code"]
            if cand not in used:
                used.add(cand)
                return cand
        chosen = scored[0][1]
        used.add(chosen)
        return chosen

    rules = [
        ("CH_LAVA_CAKE_ADDON", ("dessert", "sweet", "chocolate", "cake", "lava", "craving", "dip")),
        ("CH_LUNCH_CARRYOUT", ("lunch", "monday", "diet", "midday", "carryout", "carry-out", "takeaway", "office")),
        ("CH_RACLETTE_LTD", ("winter", "cheese", "raclette", "alpine", "poetry", "dreamy", "cinematic", "bite", "crust", "oven")),
        ("CH_MEAL_DUO_2026", ("duo", "friend", "team", "box", "race", "crew", "shift", "share", "family", "app")),
    ]
    matches = [code for code, kws in rules if any(k in text for k in kws)]
    for code in matches:
        if code not in used:
            used.add(code)
            return code
    rotation = ["CH_RACLETTE_LTD", "CH_LUNCH_CARRYOUT", "CH_MEAL_DUO_2026", "CH_LAVA_CAKE_ADDON"]
    for offset in range(len(rotation)):
        cand = rotation[(fallback_idx + offset) % len(rotation)]
        if cand not in used:
            used.add(cand)
            return cand
    chosen = matches[0] if matches else rotation[fallback_idx % len(rotation)]
    used.add(chosen)
    return chosen


def build_sample_calendar(req: BuildCalendarRequest) -> dict:
    """Turn approved/non-rejected recommendations into an IG/TikTok calendar and run guardrail checks."""
    base_date = req.start_date or date.today()

    created_items: list[dict] = []
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM content_recommendations
                WHERE COALESCE(review_status, 'PENDING_REVIEW') != 'REJECTED'
                ORDER BY
                    CASE WHEN review_status = 'APPROVED' THEN 0 ELSE 1 END,
                    id DESC
                LIMIT 5
                """
            )
            recs = list(reversed(cur.fetchall()))
            if not recs:
                return {
                    "created": 0,
                    "passed_count": 0,
                    "blocked_count": 0,
                    "message": "No active recommendations found. Run Workflow 1 first.",
                    "items": [],
                }

            cur.execute(
                """
                SELECT id, product_code, product_name, promo_terms
                FROM brand_guardrails
                WHERE is_active = TRUE
                  AND product_code != 'CH_EXPIRED_TEST_OFFER'
                  AND price_chf IS NOT NULL AND price_chf > 0
                  AND COALESCE(TRIM(promo_terms), '') != ''
                  AND valid_from <= %s AND valid_until >= %s
                  AND COALESCE(TRIM(disclaimer_en), '') != ''
                  AND COALESCE(TRIM(disclaimer_fr), '') != ''
                  AND COALESCE(TRIM(disclaimer_de), '') != ''
                ORDER BY id ASC
                """,
                (base_date, base_date),
            )
            active_offers = cur.fetchall()
            if not active_offers:
                cur.execute(
                    "SELECT id, product_code, product_name, promo_terms FROM brand_guardrails WHERE is_active = TRUE AND product_code != 'CH_EXPIRED_TEST_OFFER' ORDER BY id ASC"
                )
                active_offers = cur.fetchall()

            # Reset previous trial calendar rows so re-running Workflow 2 stays clean
            cur.execute("DELETE FROM content_calendar")

            used_codes: set[str] = set()
            for idx, rec in enumerate(recs):
                cal_format, cal_stream = _map_stream_to_calendar(rec["production_stream"])
                planned_date = base_date + timedelta(days=idx)
                product_code = _choose_guardrail_code(
                    rec, idx, used_codes=used_codes, active_offers=active_offers, cal_stream=cal_stream
                )

                cur.execute("SELECT id, product_name FROM brand_guardrails WHERE product_code = %s", (product_code,))
                gr = cur.fetchone()
                if not gr:
                    continue

                platform = rec["intended_platform"]
                if cal_format == "tiktok_video" and platform != "tiktok":
                    cal_format = "reel"
                if cal_format == "reel" and platform == "tiktok":
                    cal_format = "tiktok_video"

                campaign_name = f"Post #{idx + 1}: {gr['product_name']} ({platform.upper()} | {cal_format.replace('_', ' ').title()})"
                cur.execute(
                    """
                    INSERT INTO content_calendar (
                        recommendation_id, guardrail_id, campaign_name, platform, format,
                        production_stream, planned_date, master_language
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, 'en')
                    RETURNING *
                    """,
                    (
                        rec["id"],
                        gr["id"],
                        campaign_name,
                        platform,
                        cal_format,
                        cal_stream,
                        planned_date,
                    ),
                )
                cal_row = cur.fetchone()
                created_items.append((cal_row, product_code, planned_date))

            if req.include_blocker_test:
                cur.execute("SELECT id FROM brand_guardrails WHERE product_code = 'CH_EXPIRED_TEST_OFFER'")
                bad_gr = cur.fetchone()
                if bad_gr:
                    cur.execute(
                        """
                        INSERT INTO content_calendar (
                            guardrail_id, campaign_name, platform, format,
                            production_stream, planned_date, master_language
                        )
                        VALUES (%s, 'Guardrail Blocker Test: Expired Autumn Offer', 'instagram', 'static', 'ai_design', %s, 'en')
                        RETURNING *
                        """,
                        (bad_gr["id"], base_date + timedelta(days=5)),
                    )
                    bad_row = cur.fetchone()
                    created_items.append((bad_row, "CH_EXPIRED_TEST_OFFER", base_date + timedelta(days=5)))

    validated: list[dict] = []
    for cal_row, product_code, planned_date in created_items:
        result = validate_guardrail(
            GuardrailValidationRequest(
                product_code=product_code,
                planned_date=planned_date,
                calendar_id=cal_row["id"],
            )
        )
        validated.append(
            {
                "calendar_id": cal_row["id"],
                "campaign_name": cal_row["campaign_name"],
                "platform": cal_row["platform"],
                "format": cal_row["format"],
                "planned_date": str(planned_date),
                "product_code": product_code,
                "validation_status": result.status,
                "errors": result.errors,
            }
        )

    passed_count = sum(1 for v in validated if v["validation_status"] == "PASSED")
    blocked_count = sum(1 for v in validated if v["validation_status"] == "BLOCKED")
    return {
        "created": len(validated),
        "passed_count": passed_count,
        "blocked_count": blocked_count,
        "items": validated,
    }


LOCALIZED_OFFER_CATALOG: dict[str, dict[str, tuple[str, str]]] = {
    "CH_MEAL_DUO_2026": {
        "en": (
            "Swiss Duo Deal (2 Medium Pizzas + 1 Side)",
            "Valid online and via app only. Classic & Signature pizzas included.",
        ),
        "fr": (
            "Offre Duo Suisse (2 Pizzas Moyennes + 1 Accompagnement)",
            "Valable uniquement en ligne et sur l'app. Pizzas Classic & Signature incluses.",
        ),
        "de": (
            "Schweizer Duo-Angebot (2 Medium-Pizzen + 1 Beilage)",
            "Nur online und per App gültig. Classic- & Signature-Pizzen inbegriffen.",
        ),
    },
    "CH_LUNCH_CARRYOUT": {
        "en": (
            "Lunch Carry-Out Medium Pizza",
            "Monday to Friday, 11:00-14:00, carry-out only.",
        ),
        "fr": (
            "Pizza Moyenne à Emporter (Midi)",
            "Du lundi au vendredi, 11h00-14h00, à emporter uniquement.",
        ),
        "de": (
            "Mittags-Abholangebot Medium-Pizza",
            "Montag bis Freitag, 11:00-14:00 Uhr, nur bei Abholung.",
        ),
    },
    "CH_RACLETTE_LTD": {
        "en": (
            "Winter Alpine Raclette Pizza (Limited Edition)",
            "Available for a limited winter season while stocks last.",
        ),
        "fr": (
            "Pizza Raclette Alpine d'Hiver (Édition Limitée)",
            "Disponible pour une saison hivernale limitée jusqu'à épuisement des stocks.",
        ),
        "de": (
            "Winter-Alpen-Raclette-Pizza (Limitierte Edition)",
            "Für eine begrenzte Wintersaison erhältlich, solange der Vorrat reicht.",
        ),
    },
    "CH_LAVA_CAKE_ADDON": {
        "en": (
            "Hot Chocolate Lava Cake Add-On",
            "Add to any pizza order above CHF 18.00.",
        ),
        "fr": (
            "Fondant Chaud au Chocolat (Supplément)",
            "À ajouter à toute commande de pizza dès CHF 18.00.",
        ),
        "de": (
            "Warmer Schokoladen-Lavakuchen (Extra)",
            "Zu jeder Pizzabestellung ab CHF 18.00 hinzubestellbar.",
        ),
    },
}


def _localized_offer_fields(item: dict, lang: str) -> tuple[str, str]:
    """Return localized (product_name, promo_terms) for DE/EN/FR without leaking English into FR/DE."""
    code = str(item.get("product_code") or "").strip().upper()
    lkey = (lang or "en").lower()[:2]
    if code in LOCALIZED_OFFER_CATALOG and lkey in LOCALIZED_OFFER_CATALOG[code]:
        return LOCALIZED_OFFER_CATALOG[code][lkey]
    return str(item.get("product_name") or ""), str(item.get("promo_terms") or "")


def _call_llm_localisation_batch(items: list[dict]) -> tuple[dict, int, str, str]:
    """Call OpenAI/Gemini/local GPU once for all PASSED calendar items (5x faster, avoids timeouts)."""
    compact_items = [
        {
            "calendar_id": str(it["id"]),
            "platform": it["platform"],
            "format": it["format"],
            "stream": it["production_stream"],
            "product_name_en": _localized_offer_fields(it, "en")[0],
            "product_name_fr": _localized_offer_fields(it, "fr")[0],
            "product_name_de": _localized_offer_fields(it, "de")[0],
            "exact_price_chf": f"{float(it['price_chf']):.2f}",
            "promo_terms_en": _localized_offer_fields(it, "en")[1],
            "promo_terms_fr": _localized_offer_fields(it, "fr")[1],
            "promo_terms_de": _localized_offer_fields(it, "de")[1],
            "disclaimer_en": it["disclaimer_en"],
            "disclaimer_fr": it["disclaimer_fr"],
            "disclaimer_de": it["disclaimer_de"],
            "hook_idea": it.get("hook") or it["campaign_name"],
            "idea_summary": it.get("idea_summary") or "",
            "creative_brief": it.get("creative_brief") or it["campaign_name"],
            "reviewer_feedback": it.get("reviewer_feedback") or "",
        }
        for it in items
    ]
    prompt = (
        "You are a senior Swiss multilingual copywriter for Domino's Switzerland.\n"
        "For EACH item below, write cohesive, natural social media copy in English ('en'), French ('fr'), and Swiss German ('de').\n"
        "STRICT RULES:\n"
        "1. LANGUAGE PURITY & ACCENTS (CRITICAL): Write 'en' 100% in natural English, 'fr' 100% in natural Swiss French, and 'de' 100% in natural Swiss German (using ss instead of ß). ALWAYS preserve real French accents (é, è, ê, à, ç) and German umlauts (ä, ö, ü) in EVERY field including on_screen_text (NEVER strip accents to ASCII like 'Regime', 'a emporter', 'anfaengt', 'fidelité', 'etapes'). NEVER borrow casual English words (like 'struggle', 'Pizzabuddy', 'Deal', 'Special', 'Slide', 'Medium Pizza', 'Carry-Out', 'Add-On', 'Limited Edition', 'ninety') inside 'fr' or 'de'!\n"
        "2. GUARDRAIL ACCURACY (STRICT): Never invent or alter prices, discounts, or dates. Use product_name_en for 'en', product_name_fr for 'fr', product_name_de for 'de'. Every caption, voiceover_script, and offer_title MUST match that language and state exact_price_chf numerically as 'CHF XX.XX'. End every caption with that language's exact disclaimer verbatim (preserving accents).\n"
        "3. FORMAT AWARENESS & STORY FLOW: Match the item's 'format' ('static', 'carousel', 'reel', 'tiktok_video'): NEVER say 'video' / 'cette vidéo' for 'static' or 'carousel' posts (use 'publication'/'carrousel'/'Beitrag'). Smoothly bridge idea_summary + creative_brief with the verified offer, and apply reviewer_feedback if present.\n"
        'Return a JSON object: {"items": {"<calendar_id>": {"en": {"offer_title": "...", "caption": "...", "on_screen_text": ["...", "...", "..."], "voiceover_script": "..."}, "fr": {...}, "de": {...}}}}.\n'
        "- 'items' MUST be a JSON object keyed by each calendar_id string (NOT an array).\n"
        "- 'offer_title' MUST be the product name strictly in that target language.\n"
        "- 'on_screen_text' MUST always be an array of 3 short punchy strings (<= 40 chars each) strictly in that target language.\n"
        "- 'voiceover_script' MUST be 15-22 natural words strictly in that target language, stating the exact 'CHF XX.XX' price numerically.\n\n"
        "Items:\n" + json.dumps(compact_items, ensure_ascii=False)
    )
    parsed, tokens, provider, model_used = chat_json_with_model(prompt)
    raw_items = parsed.get("items", parsed) if isinstance(parsed, dict) else {}
    if isinstance(raw_items, list):
        mapped = {}
        for entry in raw_items:
            if isinstance(entry, dict) and entry.get("calendar_id") is not None:
                mapped[str(entry["calendar_id"])] = entry
        raw_items = mapped
    return (raw_items if isinstance(raw_items, dict) else {}), tokens, provider, model_used


def _fold_ascii(text: str) -> str:
    """Fold Unicode accents cleanly to compare accented vs unaccented legal disclaimers."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", stripped).strip().lower()


def _enforce_guardrail_in_caption(caption: str, exact_price: str | None, exact_disclaimer: str | None) -> str:
    """Guarantee verified CHF price and exact legal disclaimer are always present without unaccented duplicates."""
    out = caption.strip()
    if exact_price and exact_price not in out:
        num = exact_price.replace("CHF", "").strip()
        if num not in out:
            out = f"{out} ({exact_price})"
    disc = (exact_disclaimer or "").strip()
    if disc and disc not in out:
        folded_disc = _fold_ascii(disc)
        if folded_disc and folded_disc in _fold_ascii(out):
            # Replace an unaccented copy of the same legal disclaimer cleanly instead of duplicating it
            words = [re.escape(w) for w in disc.split() if w]
            if len(words) >= 3:
                pattern = r"\s*".join(
                    "".join(
                        f"[{ch}{unicodedata.normalize('NFKD', ch)[0]}]" if ch != unicodedata.normalize("NFKD", ch)[0] else re.escape(ch)
                        for ch in w
                    )
                    for w in disc.split()
                )
                out = re.sub(pattern, "", out, flags=re.IGNORECASE).strip()
        out = f"{out}\n\n{disc}"
    return out


def _enforce_guardrail_in_voiceover(
    vo: str,
    lang: str,
    exact_price: str | None,
    fallback_vo: str,
) -> str:
    """Reject LLM voiceovers that invent wrong prices or mix English number words into FR/DE."""
    out = (vo or "").strip()
    if not out:
        return fallback_vo

    if lang in ("fr", "de") and re.search(
        r"\b(twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|bucks|dollars)\b",
        out,
        flags=re.IGNORECASE,
    ):
        return fallback_vo

    if exact_price:
        exact_num = exact_price.replace("CHF", "").strip()
        decimals = re.findall(r"\b\d{1,3}[.,]\d{2}\b", out)
        for d in decimals:
            if d.replace(",", ".") != exact_num:
                return fallback_vo
        if exact_num not in out.replace(",", "."):
            return fallback_vo

    return out


def _normalize_lang_loc(
    raw_loc,
    fallback: dict,
    exact_price: str | None = None,
    exact_disclaimer: str | None = None,
    lang: str = "en",
    english_name: str = "",
) -> dict:
    """Guarantee valid offer_title, caption, 3-item on_screen_text array, voiceover_script, and strict guardrail text."""
    fb_offer = fallback.get("offer_title") or ""
    if isinstance(raw_loc, str):
        return {
            "offer_title": fb_offer,
            "caption": _enforce_guardrail_in_caption(raw_loc.strip() or fallback["caption"], exact_price, exact_disclaimer),
            "on_screen_text": list(fallback["on_screen_text"]),
            "voiceover_script": fallback["voiceover_script"],
        }
    if not isinstance(raw_loc, dict):
        return {
            **fallback,
            "offer_title": fb_offer,
            "caption": _enforce_guardrail_in_caption(fallback["caption"], exact_price, exact_disclaimer),
        }

    raw_offer_title = str(raw_loc.get("offer_title") or "").strip()
    if not raw_offer_title or (lang in ("fr", "de") and english_name and raw_offer_title.lower() == english_name.lower() and fb_offer):
        offer_title = fb_offer or raw_offer_title
    else:
        offer_title = raw_offer_title

    caption = str(raw_loc.get("caption") or "").strip() or fallback["caption"]
    if lang in ("fr", "de") and english_name and offer_title:
        caption = caption.replace(english_name, offer_title)
    caption = _enforce_guardrail_in_caption(caption, exact_price, exact_disclaimer)
    vo = str(raw_loc.get("voiceover_script") or "").strip() or fallback["voiceover_script"]
    if lang in ("fr", "de") and english_name and offer_title:
        vo = vo.replace(english_name, offer_title)
    vo = _enforce_guardrail_in_voiceover(vo, lang, exact_price, fallback["voiceover_script"])
    raw_ost = raw_loc.get("on_screen_text")
    if isinstance(raw_ost, str):
        ost = [s.strip() for s in raw_ost.splitlines() if s.strip()]
    elif isinstance(raw_ost, list):
        ost = [str(s).strip() for s in raw_ost if str(s).strip()]
    else:
        ost = []
    if lang in ("fr", "de") and english_name and offer_title:
        ost = [line.replace(english_name, offer_title)[:40] for line in ost]
    if ost and lang in ("fr", "de") and english_name and ost[0].lower() == english_name.lower():
        ost[0] = fallback["on_screen_text"][0]
    while len(ost) < 3:
        ost.append(fallback["on_screen_text"][len(ost)])

    return {"offer_title": offer_title, "caption": caption, "on_screen_text": ost[:3], "voiceover_script": vo}


def _mock_localisation(item: dict) -> dict:
    """Deterministic cultural EN/FR/DE adaptation anchored strictly to brand_guardrails."""
    price = f"CHF {float(item['price_chf']):.2f}"
    plat = item["platform"].upper()
    name_en, terms_en = _localized_offer_fields(item, "en")
    name_fr, terms_fr = _localized_offer_fields(item, "fr")
    name_de, terms_de = _localized_offer_fields(item, "de")

    return {
        "en": {
            "offer_title": name_en,
            "caption": f"[{plat}] {name_en} for {price}. {terms_en}\n\n{item['disclaimer_en']}",
            "on_screen_text": [name_en[:40], f"Only {price}", "Order at dominos.ch"],
            "voiceover_script": f"Ready for fresh oven flavor tonight? Enjoy {name_en} for {price} at Domino's Switzerland.",
        },
        "fr": {
            "offer_title": name_fr,
            "caption": f"[{plat}] {name_fr} à {price}. {terms_fr}\n\n{item['disclaimer_fr']}",
            "on_screen_text": [name_fr[:40], f"Seulement {price}", "Commandez sur dominos.ch"],
            "voiceover_script": f"Envie d'une pause gourmande sortie du four ce soir ? Profitez de {name_fr} pour {price} chez Domino's Suisse.",
        },
        "de": {
            "offer_title": name_de,
            "caption": f"[{plat}] {name_de} für {price}. {terms_de}\n\n{item['disclaimer_de']}",
            "on_screen_text": [name_de[:40], f"Nur {price}", "Jetzt bestellen auf dominos.ch"],
            "voiceover_script": f"Lust auf ofenfrischen Genuss? Hol dir {name_de} für {price} bei Domino's Schweiz.",
        },
    }


def _build_editable_payload(item: dict, lang: str, loc: dict) -> tuple[str, dict]:
    """Create the appropriate editable source payload per production stream."""
    price = f"CHF {float(item['price_chf']):.2f}"
    disclaimer = item[f"disclaimer_{lang}"]
    stream = item["production_stream"]
    loc_name = str(loc.get("offer_title") or _localized_offer_fields(item, lang)[0]).strip()

    if stream == "ai_video":
        rs = build_creatomate_renderscript(
            RenderScriptRequest(
                language=lang,
                hook_text=loc["on_screen_text"][0],
                offer_headline=loc_name,
                price_label=price,
                disclaimer_text=disclaimer,
            )
        )
        return f"creatomate://trial-{item['id']}-{lang}", rs

    if stream == "ai_design":
        canva_payload = {
            "template_type": "canva_autofill_carousel" if item["format"] == "carousel" else "canva_autofill_static",
            "aspect_ratio": "1:1" if item["format"] == "static" else "4:5",
            "language": lang,
            "brand_colors": {"primary_blue": "#006491", "accent_red": "#E31837"},
            "autofill_fields": {
                "slide_1_headline": loc["on_screen_text"][0],
                "slide_2_offer": f"{loc_name} ({price})",
                "slide_3_cta": loc["on_screen_text"][2],
                "legal_footer": disclaimer,
            },
        }
        return f"canva://trial-{item['id']}-{lang}", canva_payload

    localized_brief_meta = {
        "en": {
            "shots": [
                "Shot 1 (0-3s): Close-up fresh Domino's box/oven opening in-store",
                "Shot 2 (3-10s): Store team member reaction & plating",
                "Shot 3 (10-15s): Final product + CHF price callout",
            ],
            "props": ["Fresh Domino's box", "Clean store apron", "Smartphone vertical 9:16"],
        },
        "fr": {
            "shots": [
                "Plan 1 (0-3s) : Gros plan sur l'ouverture de la boîte ou du four en magasin",
                "Plan 2 (3-10s) : Réaction de l'équipe en magasin et dressage",
                "Plan 3 (10-15s) : Produit final et affichage du prix en CHF",
            ],
            "props": ["Boîte Domino's fraîchement sortie du four", "Tablier propre", "Smartphone vertical 9:16"],
        },
        "de": {
            "shots": [
                "Szene 1 (0-3s): Nahaufnahme beim Öffnen der frischen Domino's Box in der Filiale",
                "Szene 2 (3-10s): Reaktion des Filialteams beim Anrichten",
                "Szene 3 (10-15s): Fertiges Produkt mit CHF-Preiseinblendung",
            ],
            "props": ["Frische Domino's Box", "Saubere Filial-Schürze", "Smartphone hochkant 9:16"],
        },
    }[lang]
    filming_brief = {
        "stream": "employee_video",
        "language": lang,
        "duration_seconds": 15,
        "hook": loc["on_screen_text"][0],
        "shot_list": localized_brief_meta["shots"],
        "props": localized_brief_meta["props"],
        "offer_guardrail": f"{loc_name} - {price}",
        "legal_disclaimer": disclaimer,
    }
    return f"brief://trial-{item['id']}-{lang}", filming_brief


def localise_passed_calendar() -> dict:
    """Generate DE/EN/FR content versions ONLY for calendar items that passed guardrails."""
    use_mock = not is_llm_configured()
    versions_created = 0
    total_tokens = 0
    skipped_blocked = 0
    provider = "openai"
    model_used = "deterministic_fallback"

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cc.*, bg.product_code, bg.product_name, bg.price_chf, bg.promo_terms,
                       bg.disclaimer_en, bg.disclaimer_fr, bg.disclaimer_de,
                       cr.hook, cr.idea_summary, cr.creative_brief, cr.reviewer_feedback
                FROM content_calendar cc
                JOIN brand_guardrails bg ON bg.id = cc.guardrail_id
                LEFT JOIN content_recommendations cr ON cr.id = cc.recommendation_id
                ORDER BY cc.id
                """
            )
            rows = cur.fetchall()

            passed_items = [r for r in rows if r["validation_status"] == "PASSED"]
            skipped_blocked = len(rows) - len(passed_items)

            batch_locs: dict = {}
            if not use_mock and passed_items:
                try:
                    batch_locs, total_tokens, provider, model_used = _call_llm_localisation_batch(passed_items)
                except Exception as exc:
                    print(f"[Planning] LLM unavailable, falling back to deterministic EN/FR/DE copy: {exc}")
                    use_mock = True
                    model_used = "deterministic_fallback"

            for item in passed_items:
                cal_key = str(item["id"])
                fallback_locs = _mock_localisation(item)
                if use_mock:
                    locs = fallback_locs
                    total_tokens += 450
                else:
                    raw_cal = batch_locs.get(cal_key)
                    locs = raw_cal if isinstance(raw_cal, dict) else fallback_locs

                src_type = _editable_source_type(item["production_stream"])
                exact_price = f"CHF {float(item['price_chf']):.2f}"
                for lang in ("en", "fr", "de"):
                    exact_disc = item.get(f"disclaimer_{lang}")
                    loc = _normalize_lang_loc(
                        locs.get(lang),
                        fallback_locs[lang],
                        exact_price=exact_price,
                        exact_disclaimer=exact_disc,
                        lang=lang,
                        english_name=item["product_name"],
                    )
                    src_ref, payload = _build_editable_payload(item, lang, loc)
                    cur.execute(
                        """
                        INSERT INTO content_versions (
                            calendar_id, language, version_number, caption, on_screen_text,
                            voiceover_script, editable_source_type, editable_source_ref,
                            editable_payload_json, status
                        )
                        VALUES (%s, %s, 1, %s, %s::jsonb, %s, %s, %s, %s::jsonb, 'PENDING_HUMAN_APPROVAL')
                        ON CONFLICT (calendar_id, language, version_number) DO UPDATE SET
                            caption = EXCLUDED.caption,
                            on_screen_text = EXCLUDED.on_screen_text,
                            voiceover_script = EXCLUDED.voiceover_script,
                            editable_payload_json = EXCLUDED.editable_payload_json,
                            preview_media_url = NULL,
                            status = 'PENDING_HUMAN_APPROVAL'
                        """,
                        (
                            item["id"],
                            lang,
                            loc["caption"],
                            json.dumps(loc["on_screen_text"]),
                            loc["voiceover_script"],
                            src_type,
                            src_ref,
                            json.dumps(payload),
                        ),
                    )
                    versions_created += 1

            if use_mock or provider == "local_gpu_llm":
                est_cost = 0.0
            elif provider == "gemini":
                est_cost = round((total_tokens / 1000.0) * 0.0003, 4)
            elif provider == "groq":
                est_cost = round((total_tokens / 1000.0) * 0.0006, 4)
            else:
                est_cost = round((total_tokens / 1000.0) * 0.005, 4)
            cur.execute(
                """
                INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd, metadata)
                VALUES (%s, 'localise_calendar_en_fr_de', %s, %s, %s, %s::jsonb)
                """,
                (
                    provider,
                    use_mock,
                    total_tokens,
                    est_cost,
                    json.dumps({
                        "model": model_used,
                        "versions_created": versions_created,
                        "blocked_skipped": skipped_blocked,
                    }),
                ),
            )

    return {
        "versions_created": versions_created,
        "blocked_items_skipped": skipped_blocked,
        "is_mock": use_mock,
        "model": model_used,
    }
