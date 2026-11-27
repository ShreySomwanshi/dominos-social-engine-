import json
from datetime import datetime, timezone
from app.db import get_conn
from app.llm import chat_json, is_llm_configured
from app.outliers import ScrapedPostInput


def collect_mock_posts_for_watchlist() -> list[dict]:
    """Generate 20 mock IG/TikTok posts across the 10 watchlist accounts (10 normal, 10 outliers >= 2.5x)."""
    mock_templates = [
        ("reel", "Cheese pull slow-mo with Swiss raclette melt! #pizza", 3.6, 4.1),
        ("carousel", "5 secret pizza toppings our Zurich chefs love", 2.9, 3.2),
        ("static", "Friday night crunch: fresh dough baked at 450C", 1.1, 1.0),
        ("reel", "POV: You ordered 2 mins before closing", 4.8, 5.2),
        ("static", "Meet our crispy garlic knots side dish", 0.9, 1.1),
        ("tiktok_video", "Rating every Domino's dip in 15 seconds", 3.4, 3.9),
        ("tiktok_video", "How fast can we box 10 pizzas in rush hour?", 5.1, 4.6),
        ("tiktok_video", "Behind the scenes dough stretching ASMR", 2.8, 3.0),
        ("tiktok_video", "Weekend combo unboxing with friends", 1.2, 1.3),
        ("tiktok_video", "Crispy crust test: listen to that crunch", 2.7, 2.9),
    ]

    posts_payload: list[dict] = []
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM watchlist_accounts WHERE is_active = TRUE ORDER BY id")
            accounts = cur.fetchall()

            for idx, acc in enumerate(accounts):
                fmt, caption, view_mult, eng_mult = mock_templates[idx % len(mock_templates)]
                base_views = float(acc["baseline_views"] or 10000)
                base_eng = float(acc["baseline_eng"] or 500)

                # Post 1: Normal baseline post (~1.0x)
                posts_payload.append(
                    ScrapedPostInput(
                        account_id=acc["id"],
                        external_post_id=f"mock_{acc['handle']}_norm_1",
                        post_url=f"{acc['account_url']}/p/norm_1",
                        format="static" if acc["platform"] == "instagram" else "tiktok_video",
                        caption=f"Daily fresh slice update from @{acc['handle']}",
                        views_count=int(base_views * 1.05),
                        likes_count=int(base_eng * 0.8),
                        comments_count=int(base_eng * 0.1),
                        shares_count=int(base_eng * 0.1),
                        posted_at=datetime.now(timezone.utc),
                    ).model_dump(mode="json")
                )

                # Post 2: High-performing or outlier post
                total_eng = int(base_eng * eng_mult)
                posts_payload.append(
                    ScrapedPostInput(
                        account_id=acc["id"],
                        external_post_id=f"mock_{acc['handle']}_feat_2",
                        post_url=f"{acc['account_url']}/p/feat_2",
                        format=fmt,
                        caption=caption,
                        views_count=int(base_views * view_mult),
                        likes_count=int(total_eng * 0.78),
                        comments_count=int(total_eng * 0.12),
                        shares_count=int(total_eng * 0.10),
                        posted_at=datetime.now(timezone.utc),
                    ).model_dump(mode="json")
                )

            cur.execute(
                """
                INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd, metadata)
                VALUES ('apify', 'watchlist_scrape_10_accounts', TRUE, %s, 0.0000, %s::jsonb)
                """,
                (len(posts_payload), json.dumps({"accounts_scraped": len(accounts)})),
            )

    return posts_payload


def _call_llm_recommendations(outliers: list[dict]) -> tuple[list[dict], int, str]:
    """Call OpenAI or local GPU vLLM/Ollama when MOCK_MODE=false."""
    prompt = (
        "You are the creative strategist for Domino's Switzerland (DE/EN/FR).\n"
        "Using ONLY these flagged outlier posts (>=2.5x account baseline), return a JSON object "
        'with key "recommendations" containing EXACTLY 5 items:\n'
        "- 1 static_post\n- 1 carousel\n- 1 ai_video\n- 2 employee_video\n"
        "Each item must have: source_post_id (int), source_url (str), production_stream, "
        "intended_platform ('instagram' or 'tiktok'), target_language ('en', 'fr', or 'de'), "
        "idea_summary, hook, creative_insight, creative_brief.\n"
        "Do NOT invent any prices or promo codes.\n\nOutliers:\n"
        + json.dumps(outliers[:8], default=str)
    )
    parsed, tokens, provider = chat_json(prompt)
    return parsed["recommendations"], tokens, provider


def generate_five_recommendations() -> dict:
    """Create 5 source-linked recommendations from flagged >= 2.5x outliers and store in Postgres."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT rp.id, rp.post_url, rp.format, rp.caption, rp.outlier_ratio,
                       wa.platform, wa.handle
                FROM research_posts rp
                JOIN watchlist_accounts wa ON wa.id = rp.account_id
                WHERE rp.is_outlier = TRUE
                ORDER BY rp.outlier_ratio DESC, rp.id DESC
                LIMIT 10
                """
            )
            outliers = cur.fetchall()
            if not outliers:
                return {"created": 0, "message": "No >=2.5x outliers found yet. Run score-outliers first."}

            use_mock = not is_llm_configured()
            tokens_used = 1450
            est_cost = 0.0
            provider = "openai"

            if not use_mock:
                recs, tokens_used, provider = _call_llm_recommendations(outliers)
                est_cost = 0.0 if provider == "local_gpu_llm" else round((tokens_used / 1000.0) * 0.005, 4)
            else:
                def pick(idx: int) -> dict:
                    return outliers[idx % len(outliers)]

                recs = [
                    {
                        "source_post_id": pick(0)["id"],
                        "source_url": pick(0)["post_url"],
                        "production_stream": "static_post",
                        "intended_platform": "instagram",
                        "target_language": "en",
                        "idea_summary": "High-contrast 450C oven crust close-up highlighting Winter Alpine Raclette craft.",
                        "hook": "Baked at 450C in 90 seconds. Can you hear that crunch?",
                        "creative_insight": f"Source hit {pick(0)['outlier_ratio']}x baseline by focusing on macro texture and heat.",
                        "creative_brief": "Stream A static post (4:5). Macro oven-crust shot, Domino's blue accent badge, approved product name and Swiss allergen disclaimer from brand_guardrails.",
                    },
                    {
                        "source_post_id": pick(1)["id"],
                        "source_url": pick(1)["post_url"],
                        "production_stream": "carousel",
                        "intended_platform": "instagram",
                        "target_language": "de",
                        "idea_summary": "5-slide interactive Swipe Guide: Which Swiss Domino's Topping Matches Your Mood?",
                        "hook": "5 Beläge, die du in Zürich probieren musst",
                        "creative_insight": f"Listicle carousels drove {pick(1)['outlier_ratio']}x saves and shares vs account average.",
                        "creative_brief": "Stream A editable Canva 5-slide carousel (1080x1350) localized in DE, EN, FR. Slide 5 links to approved Lunch Carry-Out or Duo offer from brand_guardrails.",
                    },
                    {
                        "source_post_id": pick(2)["id"],
                        "source_url": pick(2)["post_url"],
                        "production_stream": "ai_video",
                        "intended_platform": "tiktok",
                        "target_language": "fr",
                        "idea_summary": "AI-assisted 12s cheese-pull transformation Reel/TikTok for Swiss Duo Deal.",
                        "hook": "Ce tirage de fromage suisse mérite une médaille",
                        "creative_insight": f"Fast sensory hooks triggered {pick(2)['outlier_ratio']}x view velocity in first 3 seconds.",
                        "creative_brief": "Stream B Creatomate RenderScript (9:16) with fal.ai pizza cheese-pull clip, ElevenLabs FR/DE/EN voiceover, and guardrail-validated CHF price overlay.",
                    },
                    {
                        "source_post_id": pick(3)["id"],
                        "source_url": pick(3)["post_url"],
                        "production_stream": "employee_video",
                        "intended_platform": "tiktok",
                        "target_language": "de",
                        "idea_summary": "Store Team Speed Challenge: Boxing 10 fresh pizzas during Friday dinner rush.",
                        "hook": "Wie schnell falten wir 10 Kartons im Feierabend-Stress?",
                        "creative_insight": f"Behind-the-counter employee POV outperformed polished ads by {pick(3)['outlier_ratio']}x.",
                        "creative_brief": "Stream C store filming brief: 15s vertical phone clip, natural kitchen audio + timer overlay, auto-cropped 9:16 and subtitled via WhisperX + FFmpeg.",
                    },
                    {
                        "source_post_id": pick(4)["id"],
                        "source_url": pick(4)["post_url"],
                        "production_stream": "employee_video",
                        "intended_platform": "instagram",
                        "target_language": "en",
                        "idea_summary": "Staff Taste Test: Store crew rates Domino's dips and Chocolate Lava Cake add-on.",
                        "hook": "Our Geneva pizza makers rate our dips 1 to 10",
                        "creative_insight": f"Authentic staff reactions hit {pick(4)['outlier_ratio']}x comment engagement.",
                        "creative_brief": "Stream C store filming brief: 20s 2-shot taste test in break area/counter. No unapproved promo claims; link only to CH_LAVA_CAKE_ADDON guardrail.",
                    },
                ]

            # Replace previous trial batch if re-run so dashboard cleanly shows the latest 5 recommendations
            cur.execute("DELETE FROM content_recommendations")
            inserted: list[dict] = []
            for r in recs:
                cur.execute(
                    """
                    INSERT INTO content_recommendations (
                        source_post_id, source_url, production_stream, intended_platform,
                        target_language, idea_summary, hook, creative_insight, creative_brief
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING *
                    """,
                    (
                        r["source_post_id"],
                        r["source_url"],
                        r["production_stream"],
                        r["intended_platform"],
                        r["target_language"],
                        r["idea_summary"],
                        r["hook"],
                        r["creative_insight"],
                        r["creative_brief"],
                    ),
                )
                inserted.append(cur.fetchone())

            cur.execute(
                """
                INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd, metadata)
                VALUES (%s, 'generate_5_recommendations', %s, %s, %s, %s::jsonb)
                """,
                (provider, use_mock, tokens_used, est_cost, json.dumps({"recommendations_count": len(inserted)})),
            )

    return {"created": len(inserted), "is_mock": use_mock, "recommendations": inserted}
