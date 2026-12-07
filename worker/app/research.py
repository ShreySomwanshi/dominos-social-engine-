import csv
import hashlib
import io
import json
import os
import subprocess
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from app.db import get_conn
from app.llm import chat_json_with_model, is_llm_configured
from app.outliers import ScrapedPostInput, score_and_store_posts

SWISS_WATCHLIST_ACCOUNTS = [
    ("instagram", "dominos_ch",                 "https://www.instagram.com/dominos_ch/",                 "brand_self"),
    ("instagram", "diecipizza",                 "https://www.instagram.com/diecipizza/",                 "competitor"),
    ("instagram", "pizzeria_ristorante_molino", "https://www.instagram.com/pizzeria_ristorante_molino/", "competitor"),
    ("instagram", "luigiarestaurant",           "https://www.instagram.com/luigiarestaurant/",           "competitor"),
    ("instagram", "luigia_pizzeria",            "https://www.instagram.com/luigia_pizzeria/",            "competitor"),
    ("instagram", "pizzanationzurich",          "https://www.instagram.com/pizzanationzurich/",          "competitor"),
    ("tiktok",    "diecipizza",                 "https://www.tiktok.com/@diecipizza",                    "competitor"),
    ("tiktok",    "diecipizza_fr",              "https://www.tiktok.com/@diecipizza_fr",                 "competitor"),
    ("tiktok",    "luigia_restaurant",          "https://www.tiktok.com/@luigia_restaurant",             "competitor"),
    ("tiktok",    "santaluciaschweiz",          "https://www.tiktok.com/@santaluciaschweiz",             "competitor"),
    ("tiktok",    "justeat_switzerland",        "https://www.tiktok.com/@justeat_switzerland",           "competitor"),
    ("tiktok",    "burgerking_ch",              "https://www.tiktok.com/@burgerking_ch",                 "competitor"),
]


def sync_swiss_watchlist_accounts() -> int:
    """Replace placeholder *_mock accounts with the approved Swiss IG/TikTok handles."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM watchlist_accounts WHERE handle LIKE '%_mock'")
            for platform, handle, url, category in SWISS_WATCHLIST_ACCOUNTS:
                cur.execute(
                    """
                    INSERT INTO watchlist_accounts (platform, handle, account_url, category)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (platform, handle) DO UPDATE SET
                        account_url = EXCLUDED.account_url,
                        category = EXCLUDED.category,
                        is_active = TRUE
                    """,
                    (platform, handle, url, category),
                )
            cur.execute("SELECT COUNT(*) AS c FROM watchlist_accounts WHERE is_active = TRUE")
            return int(cur.fetchone()["c"])


def _run_apify_actor(actor_id: str, payload: dict, token: str, wait_secs: int = 120) -> list[dict]:
    """Call Apify synchronous dataset endpoint with bounded timeout and return scraped item dicts."""
    encoded_actor = urllib.parse.quote(actor_id, safe="~")
    url = (
        f"https://api.apify.com/v2/acts/{encoded_actor}/run-sync-get-dataset-items"
        f"?token={urllib.parse.quote(token)}&timeout={wait_secs}"
    )
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=wait_secs + 15) as resp:
        raw = resp.read().decode("utf-8") or "[]"
        data = json.loads(raw)
        return data if isinstance(data, list) else []


def _map_instagram_items(items: list[dict], handle_map: dict[str, dict]) -> list[dict]:
    """Normalize apify/instagram-post-scraper items into ScrapedPostInput dicts."""
    mapped: list[dict] = []
    for item in items:
        owner = (item.get("ownerUsername") or "").strip().lower()
        if not owner:
            input_url = (item.get("inputUrl") or "").rstrip("/")
            owner = input_url.split("/")[-1].lower() if input_url else ""
        acc = handle_map.get(owner)
        if not acc:
            continue

        raw_type = (item.get("type") or "").lower()
        if raw_type in ("video", "reel") or item.get("productType") == "clips":
            fmt = "reel"
        elif raw_type == "sidecar":
            fmt = "carousel"
        else:
            fmt = "static"

        ext_id = str(item.get("shortCode") or item.get("id") or "")
        post_url = item.get("url") or (f"https://www.instagram.com/p/{ext_id}/" if ext_id else acc["account_url"])
        if not ext_id:
            continue

        mapped.append(
            ScrapedPostInput(
                account_id=acc["id"],
                external_post_id=ext_id,
                post_url=post_url,
                format=fmt,
                caption=(item.get("caption") or "")[:1000],
                views_count=max(0, int(item.get("videoViewCount") or item.get("videoPlayCount") or 0)),
                likes_count=max(0, int(item.get("likesCount") or 0)),
                comments_count=max(0, int(item.get("commentsCount") or 0)),
                shares_count=0,
                posted_at=item.get("timestamp") or datetime.now(timezone.utc),
            ).model_dump(mode="json")
        )
    return mapped


def _map_tiktok_items(items: list[dict], handle_map: dict[str, dict]) -> list[dict]:
    """Normalize clockworks/tiktok-scraper items into ScrapedPostInput dicts."""
    mapped: list[dict] = []
    for item in items:
        author = item.get("authorMeta") or {}
        handle = (author.get("name") or "").strip().lower().lstrip("@")
        acc = handle_map.get(handle)
        if not acc:
            continue

        ext_id = str(item.get("id") or "")
        post_url = item.get("webVideoUrl") or acc["account_url"]
        if not ext_id:
            continue

        posted = datetime.now(timezone.utc)
        if item.get("createTime"):
            posted = datetime.fromtimestamp(int(item["createTime"]), tz=timezone.utc)

        mapped.append(
            ScrapedPostInput(
                account_id=acc["id"],
                external_post_id=ext_id,
                post_url=post_url,
                format="tiktok_video",
                caption=(item.get("text") or "")[:1000],
                views_count=max(0, int(item.get("playCount") or 0)),
                likes_count=max(0, int(item.get("diggCount") or 0)),
                comments_count=max(0, int(item.get("commentCount") or 0)),
                shares_count=max(0, int(item.get("shareCount") or 0)),
                posted_at=posted,
            ).model_dump(mode="json")
        )
    return mapped


def _parse_ytdlp_posted_at(item: dict) -> datetime:
    """Parse yt-dlp unix timestamp or YYYYMMDD upload_date safely."""
    if item.get("timestamp"):
        try:
            return datetime.fromtimestamp(int(item["timestamp"]), tz=timezone.utc)
        except (ValueError, TypeError, OSError):
            pass
    up = str(item.get("upload_date") or "").strip()
    if len(up) == 8 and up.isdigit():
        try:
            return datetime.strptime(up, "%Y%m%d").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def _scrape_single_tiktok_ytdlp(acc: dict, limit: int = 5) -> list[dict]:
    """Use yt-dlp (free, no Apify key) to fetch public TikTok video metrics for one profile."""
    cmd = [
        "yt-dlp",
        "--dump-json",
        "--flat-playlist",
        "--no-warnings",
        "--ignore-errors",
        "--playlist-end", str(limit),
        acc["account_url"],
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except Exception as exc:
        print(f"[yt-dlp TikTok] {acc['handle']} skipped: {exc}")
        return []

    mapped: list[dict] = []
    for line in (res.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        ext_id = str(item.get("id") or "")
        if not ext_id:
            continue
        post_url = item.get("webpage_url") or item.get("url") or f"https://www.tiktok.com/@{acc['handle']}/video/{ext_id}"
        caption = (item.get("description") or item.get("title") or item.get("fulltitle") or "")[:1000]
        mapped.append(
            ScrapedPostInput(
                account_id=acc["id"],
                external_post_id=ext_id,
                post_url=post_url,
                format="tiktok_video",
                caption=caption,
                views_count=max(0, int(item.get("view_count") or 0)),
                likes_count=max(0, int(item.get("like_count") or 0)),
                comments_count=max(0, int(item.get("comment_count") or 0)),
                shares_count=max(0, int(item.get("repost_count") or item.get("share_count") or 0)),
                posted_at=_parse_ytdlp_posted_at(item),
            ).model_dump(mode="json")
        )
    return mapped


def collect_free_tiktok_posts_via_ytdlp(accounts: list[dict], results_per_account: int = 5) -> list[dict]:
    """Scrape public TikTok accounts for free using yt-dlp (no APIFY_API_TOKEN required)."""
    tt_accounts = [a for a in accounts if a["platform"] == "tiktok" and a.get("is_active", True)]
    if not tt_accounts:
        return []

    collected: list[dict] = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(_scrape_single_tiktok_ytdlp, acc, results_per_account) for acc in tt_accounts]
        for fut in futures:
            try:
                collected.extend(fut.result())
            except Exception:
                continue

    if collected:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd, metadata)
                    VALUES ('ytdlp_free_tiktok', 'free_tiktok_watchlist_scrape', FALSE, %s, 0.0000, %s::jsonb)
                    """,
                    (len(collected), json.dumps({"tiktok_accounts_queried": len(tt_accounts)})),
                )
    return collected


def import_watchlist_posts_from_csv(csv_text: str) -> dict:
    """Import competitor/brand IG & TikTok metrics from CSV, score >=2.5x outliers, and store in Postgres."""
    cleaned = (csv_text or "").lstrip("\ufeff").strip()
    if not cleaned:
        raise ValueError("CSV file is empty.")

    reader = csv.DictReader(io.StringIO(cleaned))
    if not reader.fieldnames:
        raise ValueError("CSV header row is missing.")

    norm_rows: list[dict] = []
    for raw in reader:
        norm_rows.append({(k or "").strip().lower(): (v or "").strip() for k, v in raw.items() if k is not None})
    if not norm_rows:
        raise ValueError("No post rows found in CSV.")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM watchlist_accounts ORDER BY id")
            accounts = cur.fetchall()
            by_key = {(a["platform"].lower(), a["handle"].lower()): a for a in accounts}
            by_handle = {a["handle"].lower(): a for a in accounts}

            scraped: list[ScrapedPostInput] = []
            for idx, row in enumerate(norm_rows):
                handle = (row.get("handle") or row.get("username") or row.get("account") or "").lstrip("@").lower()
                if not handle:
                    continue
                plat = (row.get("platform") or "").lower()
                acc = by_key.get((plat, handle)) if plat else by_handle.get(handle)
                if not acc:
                    plat = plat if plat in ("instagram", "tiktok") else "instagram"
                    acc_url = (
                        f"https://www.tiktok.com/@{handle}"
                        if plat == "tiktok"
                        else f"https://www.instagram.com/{handle}/"
                    )
                    cur.execute(
                        """
                        INSERT INTO watchlist_accounts (platform, handle, account_url, category)
                        VALUES (%s, %s, %s, 'competitor')
                        ON CONFLICT (platform, handle) DO UPDATE SET is_active = TRUE
                        RETURNING *
                        """,
                        (plat, handle, acc_url),
                    )
                    acc = cur.fetchone()
                    by_key[(plat, handle)] = acc
                    by_handle[handle] = acc

                raw_fmt = (row.get("format") or "").lower()
                if raw_fmt not in ("static", "carousel", "reel", "tiktok_video"):
                    raw_fmt = "tiktok_video" if acc["platform"] == "tiktok" else "reel"

                post_url = row.get("post_url") or row.get("url") or acc["account_url"]
                ext_id = row.get("external_post_id") or row.get("post_id") or (
                    "csv_" + hashlib.sha1(f"{acc['platform']}:{handle}:{post_url}:{idx}".encode("utf-8")).hexdigest()[:12]
                )

                def _to_int(val: str) -> int:
                    try:
                        return max(0, int(float(val.replace(",", "")))) if val else 0
                    except ValueError:
                        return 0

                posted_at = datetime.now(timezone.utc)
                if row.get("posted_at"):
                    try:
                        posted_at = datetime.fromisoformat(row["posted_at"].replace("Z", "+00:00"))
                    except ValueError:
                        pass

                scraped.append(
                    ScrapedPostInput(
                        account_id=acc["id"],
                        external_post_id=ext_id,
                        post_url=post_url,
                        format=raw_fmt,
                        caption=(row.get("caption") or "")[:1000],
                        views_count=_to_int(row.get("views_count") or row.get("views") or ""),
                        likes_count=_to_int(row.get("likes_count") or row.get("likes") or ""),
                        comments_count=_to_int(row.get("comments_count") or row.get("comments") or ""),
                        shares_count=_to_int(row.get("shares_count") or row.get("shares") or ""),
                        posted_at=posted_at,
                    )
                )

    if not scraped:
        raise ValueError("No valid rows with a 'handle' column were found in the CSV.")

    scored = score_and_store_posts(scraped)
    flagged = [p for p in scored if p["is_outlier"]]

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd, metadata)
                VALUES ('csv_watchlist_import', 'manual_csv_research_import', FALSE, %s, 0.0000, %s::jsonb)
                """,
                (len(scored), json.dumps({"outliers_flagged": len(flagged)})),
            )

    return {"imported": len(scored), "outliers_flagged": len(flagged), "posts": scored}


def collect_posts_for_watchlist(results_per_account: int = 3) -> list[dict]:
    """Scrape active IG/TikTok watchlist accounts via chunked Apify calls, with safe fallback on timeout."""
    token = os.getenv("APIFY_API_TOKEN", "").strip()
    if not token:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM watchlist_accounts WHERE is_active = TRUE ORDER BY id")
                accounts = cur.fetchall()

        free_posts: list[dict] = []
        if os.getenv("FREE_TIKTOK_SCRAPE", "true").lower() == "true":
            free_posts = collect_free_tiktok_posts_via_ytdlp(accounts, results_per_account=min(results_per_account, 5))

        scraped_account_ids = {p["account_id"] for p in free_posts}
        mock_posts = collect_mock_posts_for_watchlist()
        fallback_posts = [p for p in mock_posts if p["account_id"] not in scraped_account_ids]
        return free_posts + fallback_posts

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM watchlist_accounts WHERE is_active = TRUE ORDER BY id")
            accounts = cur.fetchall()

    ig_accounts = {a["handle"].lower(): a for a in accounts if a["platform"] == "instagram"}
    tt_accounts = {a["handle"].lower(): a for a in accounts if a["platform"] == "tiktok"}

    posts_payload: list[dict] = []
    errors: list[str] = []

    def _chunk_handles(handles: list[str], size: int = 2) -> list[list[str]]:
        return [handles[i : i + size] for i in range(0, len(handles), size)]

    def _scrape_ig_batch(batch: list[str]) -> list[dict]:
        items = _run_apify_actor(
            "apify~instagram-post-scraper",
            {"username": batch, "resultsLimit": results_per_account},
            token,
            wait_secs=65,
        )
        return _map_instagram_items(items, ig_accounts)

    def _scrape_tt_batch(batch: list[str]) -> list[dict]:
        items = _run_apify_actor(
            "clockworks~tiktok-scraper",
            {"profiles": batch, "resultsPerPage": results_per_account},
            token,
            wait_secs=65,
        )
        return _map_tiktok_items(items, tt_accounts)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = {}
        for idx, batch in enumerate(_chunk_handles(list(ig_accounts.keys()), 2)):
            futs[f"instagram_{idx}_{'+'.join(batch)}"] = pool.submit(_scrape_ig_batch, batch)
        for idx, batch in enumerate(_chunk_handles(list(tt_accounts.keys()), 2)):
            futs[f"tiktok_{idx}_{'+'.join(batch)}"] = pool.submit(_scrape_tt_batch, batch)
        for label, fut in futs.items():
            try:
                posts_payload.extend(fut.result())
            except Exception as exc:
                errors.append(f"{label}_apify_error: {exc}")

    with get_conn() as conn:
        with conn.cursor() as cur:
            apify_est = round(len(posts_payload) * 0.0025, 4) if posts_payload else 0.0
            cur.execute(
                """
                INSERT INTO api_usage_logs (service_name, operation, is_mock, units_used, estimated_cost_usd, metadata)
                VALUES ('apify', 'live_watchlist_scrape_ig_tiktok', FALSE, %s, %s, %s::jsonb)
                """,
                (
                    len(posts_payload),
                    apify_est,
                    json.dumps({
                        "accounts": len(accounts),
                        "actors": ["apify~instagram-post-scraper", "clockworks~tiktok-scraper"],
                        "pricing_note": "Estimated ~$0.0025/post (Apify pay-per-result estimate)",
                        "errors": errors,
                        "fallback_triggered": len(posts_payload) == 0 and bool(errors),
                    }),
                ),
            )

    if errors:
        print(f"[Research Apify] Partial/timeout errors ({len(posts_payload)} posts collected): {'; '.join(errors)}")
    if not posts_payload:
        free_posts: list[dict] = []
        if os.getenv("FREE_TIKTOK_SCRAPE", "true").lower() == "true":
            free_posts = collect_free_tiktok_posts_via_ytdlp(accounts, results_per_account=min(results_per_account, 5))
        scraped_ids = {p["account_id"] for p in free_posts}
        mock_posts = collect_mock_posts_for_watchlist()
        return free_posts + [p for p in mock_posts if p["account_id"] not in scraped_ids]
    return posts_payload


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
                        views_count=int(base_views * 1.00),
                        likes_count=int(base_eng * 0.8),
                        comments_count=int(base_eng * 0.1),
                        shares_count=int(base_eng * 0.1),
                        posted_at=datetime.now(timezone.utc),
                    ).model_dump(mode="json")
                )

                # Post 2: Second normal baseline post so >= 3 posts exist per account for median calculation
                posts_payload.append(
                    ScrapedPostInput(
                        account_id=acc["id"],
                        external_post_id=f"mock_{acc['handle']}_norm_2",
                        post_url=f"{acc['account_url']}/p/norm_2",
                        format="static" if acc["platform"] == "instagram" else "tiktok_video",
                        caption=f"Fresh oven batch ready at @{acc['handle']}",
                        views_count=int(base_views * 1.05),
                        likes_count=int(base_eng * 0.82),
                        comments_count=int(base_eng * 0.12),
                        shares_count=int(base_eng * 0.10),
                        posted_at=datetime.now(timezone.utc),
                    ).model_dump(mode="json")
                )

                # Post 3: High-performing or outlier post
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


def _build_fallback_recommendations(outliers: list[dict]) -> list[dict]:
    """Build 5 deterministic source-linked recommendations anchored to balanced IG & TikTok outliers."""
    by_plat = {
        "instagram": [o for o in outliers if o.get("platform") == "instagram"],
        "tiktok": [o for o in outliers if o.get("platform") == "tiktok"],
    }

    def pick(platform: str, idx: int) -> dict:
        pool = by_plat.get(platform) or outliers
        return pool[idx % len(pool)]

    ig0 = pick("instagram", 0)
    ig1 = pick("instagram", 1)
    tt0 = pick("tiktok", 0)
    tt1 = pick("tiktok", 1)
    ig2 = pick("instagram", 2)

    return [
        {
            "source_post_id": ig0["id"],
            "source_url": ig0["post_url"],
            "production_stream": "static_post",
            "intended_platform": "instagram",
            "target_language": "en",
            "idea_summary": "High-contrast 450C oven crust close-up highlighting Winter Alpine Raclette craft.",
            "hook": "Baked at 450C in 90 seconds. Can you hear that crunch?",
            "creative_insight": f"Source hit {ig0['outlier_ratio']}x baseline by focusing on macro texture and heat.",
            "creative_brief": "Stream A static post (1:1). Macro oven-crust shot, Domino's blue accent badge, approved product name and Swiss allergen disclaimer from brand_guardrails.",
        },
        {
            "source_post_id": ig1["id"],
            "source_url": ig1["post_url"],
            "production_stream": "carousel",
            "intended_platform": "instagram",
            "target_language": "de",
            "idea_summary": "3-slide interactive Swipe Guide: Which Swiss Domino's Topping Matches Your Mood?",
            "hook": "5 Beläge, die du in Zürich probieren musst",
            "creative_insight": f"Listicle carousels drove {ig1['outlier_ratio']}x saves and shares vs account average.",
            "creative_brief": "Stream A editable Canva 3-slide carousel (4:5) localized in DE, EN, FR. Links to approved Lunch Carry-Out or Duo offer from brand_guardrails.",
        },
        {
            "source_post_id": tt0["id"],
            "source_url": tt0["post_url"],
            "production_stream": "ai_video",
            "intended_platform": "tiktok",
            "target_language": "fr",
            "idea_summary": "AI-assisted 12s molten dessert reveal Reel/TikTok for Hot Chocolate Lava Cake Add-On.",
            "hook": "Le cœur fondant au chocolat le plus irrésistible de Suisse",
            "creative_insight": f"Fast sensory dessert hooks triggered {tt0['outlier_ratio']}x view velocity in first 3 seconds.",
            "creative_brief": "Stream B Creatomate RenderScript (9:16) with molten chocolate lava cake visual, voiceover, and CH_LAVA_CAKE_ADDON CHF price overlay.",
        },
        {
            "source_post_id": tt1["id"],
            "source_url": tt1["post_url"],
            "production_stream": "employee_video",
            "intended_platform": "tiktok",
            "target_language": "de",
            "idea_summary": "Store Team Dough Craft: Hand-stretching fresh pizza dough during Friday rush for Lunch Carry-Out.",
            "hook": "Handgezogener Pizzateig frisch für dich gebacken",
            "creative_insight": f"Behind-the-counter pizza maker POV outperformed polished ads by {tt1['outlier_ratio']}x.",
            "creative_brief": "Stream C store filming brief: 15s vertical pizza-making clip, natural kitchen audio, auto-cropped 9:16 and subtitled via Whisper + FFmpeg.",
        },
        {
            "source_post_id": ig2["id"],
            "source_url": ig2["post_url"],
            "production_stream": "employee_video",
            "intended_platform": "instagram",
            "target_language": "en",
            "idea_summary": "Pizza Maker Secrets: Why hand-stretched dough beats a rolling pin for our Swiss Duo Deal.",
            "hook": "Watch our chef stretch fresh Swiss pizza dough in 10 seconds",
            "creative_insight": f"Authentic pizza-making craft hit {ig2['outlier_ratio']}x comment engagement.",
            "creative_brief": "Stream C store filming brief: 15s kitchen dough-stretching POV; link to Swiss Duo Deal or Lunch Carry-Out pizza guardrail.",
        },
    ]


def _normalize_llm_recommendations(
    raw_recs: object,
    outliers: list[dict],
    fallback_recs: list[dict],
) -> list[dict]:
    """Validate and sanitize LLM recommendations against Postgres CHECK constraints and balanced platform outlier IDs."""
    outlier_by_id = {int(o["id"]): o for o in outliers}
    by_plat = {
        "instagram": [o for o in outliers if o.get("platform") == "instagram"],
        "tiktok": [o for o in outliers if o.get("platform") == "tiktok"],
    }
    stream_aliases = {
        "static_post": "static_post",
        "static": "static_post",
        "image": "static_post",
        "carousel": "carousel",
        "ai_video": "ai_video",
        "reel": "ai_video",
        "video": "ai_video",
        "tiktok_video": "ai_video",
        "employee_video": "employee_video",
        "store_video": "employee_video",
        "staff_video": "employee_video",
    }
    valid_platforms = {"instagram", "tiktok"}
    valid_langs = {"de", "en", "fr"}

    items = raw_recs if isinstance(raw_recs, list) else []
    cleaned: list[dict] = []
    for idx in range(5):
        fb = fallback_recs[idx]
        raw = items[idx] if idx < len(items) and isinstance(items[idx], dict) else {}

        raw_stream = str(raw.get("production_stream") or "").strip().lower()
        stream = stream_aliases.get(raw_stream, fb["production_stream"])

        raw_plat = str(raw.get("intended_platform") or "").strip().lower()
        platform = raw_plat if raw_plat in valid_platforms else fb["intended_platform"]

        raw_lang = str(raw.get("target_language") or "").strip().lower()[:2]
        lang = raw_lang if raw_lang in valid_langs else fb["target_language"]

        raw_sid = raw.get("source_post_id")
        try:
            sid = int(raw_sid) if raw_sid is not None else None
        except (TypeError, ValueError):
            sid = None
        plat_pool = by_plat.get(platform) or outliers
        src_row = outlier_by_id.get(sid) if sid in outlier_by_id else plat_pool[idx % len(plat_pool)]
        if by_plat.get(platform) and src_row.get("platform") != platform:
            src_row = plat_pool[idx % len(plat_pool)]

        cleaned.append(
            {
                "source_post_id": int(src_row["id"]),
                "source_url": src_row["post_url"],
                "production_stream": stream,
                "intended_platform": platform,
                "target_language": lang,
                "idea_summary": str(raw.get("idea_summary") or "").strip() or fb["idea_summary"],
                "hook": str(raw.get("hook") or "").strip() or fb["hook"],
                "creative_insight": str(raw.get("creative_insight") or "").strip() or fb["creative_insight"],
                "creative_brief": str(raw.get("creative_brief") or "").strip() or fb["creative_brief"],
            }
        )
    return cleaned


def _call_llm_recommendations(outliers: list[dict]) -> tuple[list[dict], int, str, str]:
    """Call Gemini, OpenAI, or local GPU LLM to generate 5 balanced, source-linked recommendations."""
    prompt = (
        "You are the creative strategist for Domino's Switzerland (DE/EN/FR).\n"
        "Using ONLY these balanced Instagram & TikTok outlier posts (>=2.5x account baseline), return a JSON object "
        'with key "recommendations" containing EXACTLY 5 items:\n'
        "- 1 static_post (instagram)\n- 1 carousel (instagram)\n- 1 ai_video (tiktok)\n- 2 employee_video (1 tiktok, 1 instagram)\n"
        "Keep 'employee_video' concepts focused on store kitchen/pizza-making craft, and put dessert/lava cake concepts on 'ai_video' or 'carousel'.\n"
        "Link Instagram ideas to Instagram outlier posts and TikTok ideas to TikTok outlier posts whenever available.\n"
        "Each item must have: source_post_id (int), source_url (str), production_stream, "
        "intended_platform ('instagram' or 'tiktok'), target_language ('en', 'fr', or 'de'), "
        "idea_summary, hook, creative_insight, creative_brief.\n"
        "Do NOT invent any prices or promo codes.\n\nOutliers:\n"
        + json.dumps(outliers[:10], default=str)
    )
    parsed, tokens, provider, model_used = chat_json_with_model(prompt)
    return parsed.get("recommendations", []), tokens, provider, model_used


def generate_five_recommendations() -> dict:
    """Create 5 balanced source-linked recommendations from flagged >= 2.5x IG & TikTok outliers."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                WITH ranked AS (
                    SELECT rp.id, rp.post_url, rp.format, rp.caption, rp.outlier_ratio,
                           wa.platform, wa.handle,
                           ROW_NUMBER() OVER (
                               PARTITION BY wa.platform
                               ORDER BY rp.outlier_ratio DESC, rp.id DESC
                           ) AS rn
                    FROM research_posts rp
                    JOIN watchlist_accounts wa ON wa.id = rp.account_id
                    WHERE rp.is_outlier = TRUE
                )
                SELECT id, post_url, format, caption, outlier_ratio, platform, handle
                FROM ranked
                WHERE rn <= 5
                ORDER BY rn ASC, outlier_ratio DESC
                LIMIT 10
                """
            )
            outliers = cur.fetchall()
            if not outliers:
                return {"created": 0, "message": "No >=2.5x outliers found yet. Run score-outliers first."}

            fallback_recs = _build_fallback_recommendations(outliers)
            use_mock = not is_llm_configured()
            tokens_used = 1450
            est_cost = 0.0
            provider = "openai"
            model_used = "deterministic_fallback"
            recs = fallback_recs

            if not use_mock:
                try:
                    raw_recs, tokens_used, provider, model_used = _call_llm_recommendations(outliers)
                    recs = _normalize_llm_recommendations(raw_recs, outliers, fallback_recs)
                    if provider == "local_gpu_llm":
                        est_cost = 0.0
                    elif provider == "gemini":
                        est_cost = round((tokens_used / 1000.0) * 0.0003, 4)
                    elif provider == "groq":
                        est_cost = round((tokens_used / 1000.0) * 0.0006, 4)
                    else:
                        est_cost = round((tokens_used / 1000.0) * 0.005, 4)
                except Exception as exc:
                    print(f"[Research] LLM unavailable, falling back to deterministic ideas: {exc}")
                    use_mock = True
                    model_used = "deterministic_fallback"

            # Clean up stale unreviewed & unlinked ideas while preserving reviewed or calendar-linked history
            cur.execute(
                """
                DELETE FROM content_recommendations cr
                WHERE COALESCE(cr.review_status, 'PENDING_REVIEW') = 'PENDING_REVIEW'
                  AND NOT EXISTS (
                      SELECT 1 FROM content_calendar cc WHERE cc.recommendation_id = cr.id
                  )
                """
            )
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
                (
                    provider,
                    use_mock,
                    tokens_used,
                    est_cost,
                    json.dumps({
                        "model": model_used,
                        "recommendations_count": len(inserted),
                        "outliers_considered": len(outliers),
                    }),
                ),
            )

    return {"created": len(inserted), "is_mock": use_mock, "model": model_used, "recommendations": inserted}
