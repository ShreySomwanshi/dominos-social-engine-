import json
from datetime import date, timedelta
from typing import Optional
from pydantic import BaseModel

from app.creatomate import RenderScriptRequest, build_creatomate_renderscript
from app.db import get_conn
from app.llm import chat_json, is_llm_configured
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


def build_sample_calendar(req: BuildCalendarRequest) -> dict:
    """Turn the 5 research recommendations into an IG/TikTok calendar and run guardrail checks."""
    base_date = req.start_date or date(2026, 12, 1)
    product_rotation = [
        "CH_RACLETTE_LTD",
        "CH_LUNCH_CARRYOUT",
        "CH_MEAL_DUO_2026",
        "CH_MEAL_DUO_2026",
        "CH_LAVA_CAKE_ADDON",
    ]

    created_items: list[dict] = []
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM content_recommendations ORDER BY id")
            recs = cur.fetchall()
            if not recs:
                return {
                    "created": 0,
                    "passed_count": 0,
                    "blocked_count": 0,
                    "message": "No recommendations found. Run Workflow 1 first.",
                    "items": [],
                }

            # Reset previous trial calendar rows so re-running Workflow 2 stays clean
            cur.execute("DELETE FROM content_calendar")

            for idx, rec in enumerate(recs):
                cal_format, cal_stream = _map_stream_to_calendar(rec["production_stream"])
                planned_date = base_date + timedelta(days=idx)
                product_code = product_rotation[idx % len(product_rotation)]

                cur.execute("SELECT id FROM brand_guardrails WHERE product_code = %s", (product_code,))
                gr = cur.fetchone()
                if not gr:
                    continue

                platform = rec["intended_platform"]
                if cal_format == "tiktok_video" and platform != "tiktok":
                    cal_format = "reel"
                if cal_format == "reel" and platform == "tiktok":
                    cal_format = "tiktok_video"

                campaign_name = f"Trial Plan #{idx + 1}: {rec['production_stream'].replace('_', ' ').title()} ({platform.upper()})"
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


def _call_llm_localisation(item: dict) -> tuple[dict, int, str]:
    """Call OpenAI or local GPU vLLM/Ollama for cultural EN -> FR & DE adaptation."""
    prompt = (
        "You are a Swiss multilingual social media copywriter for Domino's Switzerland.\n"
        "Localise (do NOT literally translate) the concept for platform="
        f"{item['platform']}, format={item['format']}, stream={item['production_stream']}.\n"
        "STRICT RULES:\n"
        f"- Product: {item['product_name']}\n"
        f"- Exact Price: CHF {item['price_chf']:.2f}\n"
        f"- Promo Terms: {item['promo_terms']}\n"
        f"- Exact EN Disclaimer: {item['disclaimer_en']}\n"
        f"- Exact FR Disclaimer: {item['disclaimer_fr']}\n"
        f"- Exact DE Disclaimer: {item['disclaimer_de']}\n"
        "Never alter the price or invent discounts.\n"
        "Return JSON with keys 'en', 'fr', 'de'. Each language object must have:\n"
        "- caption (str, include exact CHF price and exact disclaimer for that language)\n"
        "- on_screen_text (array of 3 short strings, <= 45 chars each)\n"
        "- voiceover_script (str, 15-25 words)\n\n"
        f"Hook idea: {item.get('hook') or item['campaign_name']}\n"
        f"Brief: {item.get('creative_brief') or item['campaign_name']}"
    )
    return chat_json(prompt)


def _mock_localisation(item: dict) -> dict:
    """Deterministic cultural EN/FR/DE adaptation anchored strictly to brand_guardrails."""
    price = f"CHF {float(item['price_chf']):.2f}"
    name = item["product_name"]
    terms = item["promo_terms"]
    plat = item["platform"].upper()

    return {
        "en": {
            "caption": f"[{plat}] {name} for {price}. {terms}\n\n{item['disclaimer_en']}",
            "on_screen_text": [name[:40], f"Only {price}", "Order at dominos.ch"],
            "voiceover_script": f"Craving fresh pizza tonight? Grab the {name} for {price} at Domino's Switzerland.",
        },
        "fr": {
            "caption": f"[{plat}] {name} à {price}. {terms}\n\n{item['disclaimer_fr']}",
            "on_screen_text": [name[:40], f"Seulement {price}", "Commandez sur dominos.ch"],
            "voiceover_script": f"Envie d'une pizza bien chaude ce soir ? Profitez de {name} pour {price} chez Domino's Suisse.",
        },
        "de": {
            "caption": f"[{plat}] {name} für {price}. {terms}\n\n{item['disclaimer_de']}",
            "on_screen_text": [name[:40], f"Nur {price}", "Jetzt auf dominos.ch"],
            "voiceover_script": f"Lust auf ofenfrische Pizza? Hol dir {name} für {price} bei Domino's Schweiz.",
        },
    }


def _build_editable_payload(item: dict, lang: str, loc: dict) -> tuple[str, dict]:
    """Create the appropriate editable source payload per production stream."""
    price = f"CHF {float(item['price_chf']):.2f}"
    disclaimer = item[f"disclaimer_{lang}"]
    stream = item["production_stream"]

    if stream == "ai_video":
        rs = build_creatomate_renderscript(
            RenderScriptRequest(
                language=lang,
                hook_text=loc["on_screen_text"][0],
                offer_headline=item["product_name"],
                price_label=price,
                disclaimer_text=disclaimer,
            )
        )
        return f"creatomate://trial-{item['id']}-{lang}", rs

    if stream == "ai_design":
        canva_payload = {
            "template_type": "canva_autofill_carousel" if item["format"] == "carousel" else "canva_autofill_static",
            "language": lang,
            "brand_colors": {"primary_blue": "#006491", "accent_red": "#E31837"},
            "autofill_fields": {
                "slide_1_headline": loc["on_screen_text"][0],
                "slide_2_offer": f"{item['product_name']} ({price})",
                "slide_3_cta": loc["on_screen_text"][2],
                "legal_footer": disclaimer,
            },
        }
        return f"canva://trial-{item['id']}-{lang}", canva_payload

    filming_brief = {
        "stream": "employee_video",
        "language": lang,
        "duration_seconds": 15,
        "hook": loc["on_screen_text"][0],
        "shot_list": [
            "Shot 1 (0-3s): Close-up pizza box/oven opening in-store",
            "Shot 2 (3-10s): Staff team member reaction / plating",
            "Shot 3 (10-15s): Final product + CHF price callout",
        ],
        "props": ["Freshly baked Domino's box", "Clean store apron", "Smartphone vertical 9:16"],
        "offer_guardrail": f"{item['product_name']} - {price}",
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

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cc.*, bg.product_name, bg.price_chf, bg.promo_terms,
                       bg.disclaimer_en, bg.disclaimer_fr, bg.disclaimer_de,
                       cr.hook, cr.creative_brief
                FROM content_calendar cc
                JOIN brand_guardrails bg ON bg.id = cc.guardrail_id
                LEFT JOIN content_recommendations cr ON cr.id = cc.recommendation_id
                ORDER BY cc.id
                """
            )
            rows = cur.fetchall()

            for item in rows:
                if item["validation_status"] != "PASSED":
                    skipped_blocked += 1
                    continue

                if use_mock:
                    locs = _mock_localisation(item)
                    tokens = 450
                else:
                    locs, tokens, provider = _call_llm_localisation(item)
                total_tokens += tokens

                src_type = _editable_source_type(item["production_stream"])
                for lang in ("en", "fr", "de"):
                    loc = locs[lang]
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
                            editable_payload_json = EXCLUDED.editable_payload_json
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

            est_cost = 0.0 if (use_mock or provider == "local_gpu_llm") else round((total_tokens / 1000.0) * 0.005, 4)
            cur.execute(
                """
                INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd, metadata)
                VALUES (%s, 'localise_calendar_en_fr_de', %s, %s, %s, %s::jsonb)
                """,
                (provider, use_mock, total_tokens, est_cost, json.dumps({"versions_created": versions_created, "blocked_skipped": skipped_blocked})),
            )

    return {
        "versions_created": versions_created,
        "blocked_items_skipped": skipped_blocked,
        "is_mock": use_mock,
    }
