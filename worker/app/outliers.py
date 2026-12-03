from collections import defaultdict
from datetime import datetime
from statistics import median
from typing import Optional
from pydantic import BaseModel, Field
from app.db import get_conn

OUTLIER_THRESHOLD = 2.5


class ScrapedPostInput(BaseModel):
    account_id: int
    external_post_id: str
    post_url: str
    format: str = Field(..., pattern="^(static|carousel|reel|tiktok_video)$")
    caption: str = ""
    views_count: int = 0
    likes_count: int = 0
    comments_count: int = 0
    shares_count: int = 0
    posted_at: Optional[datetime] = None


def compute_outlier_ratio(
    views_count: int,
    engagement_total: int,
    baseline_views: float,
    baseline_eng: float,
) -> tuple[float, bool]:
    """Return (outlier_ratio, is_outlier) where is_outlier is True iff ratio >= 2.5x."""
    view_ratio = (views_count / baseline_views) if baseline_views > 0 else 0.0
    eng_ratio = (engagement_total / baseline_eng) if baseline_eng > 0 else 0.0
    ratio = round(max(view_ratio, eng_ratio), 2)
    return ratio, ratio >= OUTLIER_THRESHOLD


def _refresh_account_baselines(cur, posts: list[ScrapedPostInput]) -> None:
    """Compute median views/engagement baselines across stored + incoming posts when >= 3 posts exist."""
    by_account: dict[int, dict[str, tuple[int, int]]] = defaultdict(dict)
    for p in posts:
        eng = p.likes_count + p.comments_count + p.shares_count
        by_account[p.account_id][p.external_post_id] = (p.views_count, eng)

    for account_id, incoming_map in by_account.items():
        cur.execute(
            """
            SELECT external_post_id, views_count, engagement_total
            FROM research_posts
            WHERE account_id = %s
            """,
            (account_id,),
        )
        merged: dict[str, tuple[int, int]] = {}
        for row in cur.fetchall():
            merged[row["external_post_id"]] = (
                int(row["views_count"] or 0),
                int(row["engagement_total"] or 0),
            )
        merged.update(incoming_map)

        if len(merged) < 3:
            continue
        views_vals = [v for v, _ in merged.values() if v > 0]
        eng_vals = [e for _, e in merged.values()]
        med_views = float(median(views_vals)) if views_vals else 0.0
        med_eng = float(median(eng_vals)) if eng_vals else 0.0
        cur.execute(
            """
            UPDATE watchlist_accounts
            SET baseline_views = %s,
                baseline_eng = %s
            WHERE id = %s
            """,
            (round(med_views, 2), round(med_eng, 2), account_id),
        )


def score_and_store_posts(posts: list[ScrapedPostInput]) -> list[dict]:
    """Score scraped posts against each watchlist account's baseline and upsert into Postgres."""
    results: list[dict] = []
    with get_conn() as conn:
        with conn.cursor() as cur:
            _refresh_account_baselines(cur, posts)

            for post in posts:
                cur.execute(
                    "SELECT id, handle, platform, baseline_views, baseline_eng "
                    "FROM watchlist_accounts WHERE id = %s",
                    (post.account_id,),
                )
                account = cur.fetchone()
                if not account:
                    continue

                engagement_total = post.likes_count + post.comments_count + post.shares_count
                ratio, is_outlier = compute_outlier_ratio(
                    post.views_count,
                    engagement_total,
                    float(account["baseline_views"] or 0),
                    float(account["baseline_eng"] or 0),
                )

                cur.execute(
                    """
                    INSERT INTO research_posts (
                        account_id, external_post_id, post_url, format, caption,
                        views_count, likes_count, comments_count, shares_count,
                        outlier_ratio, is_outlier, posted_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (account_id, external_post_id) DO UPDATE SET
                        views_count = EXCLUDED.views_count,
                        likes_count = EXCLUDED.likes_count,
                        comments_count = EXCLUDED.comments_count,
                        shares_count = EXCLUDED.shares_count,
                        outlier_ratio = EXCLUDED.outlier_ratio,
                        is_outlier = EXCLUDED.is_outlier,
                        collected_at = NOW()
                    RETURNING id, account_id, external_post_id, post_url, format,
                              views_count, engagement_total, outlier_ratio, is_outlier
                    """,
                    (
                        post.account_id,
                        post.external_post_id,
                        post.post_url,
                        post.format,
                        post.caption,
                        post.views_count,
                        post.likes_count,
                        post.comments_count,
                        post.shares_count,
                        ratio,
                        is_outlier,
                        post.posted_at,
                    ),
                )
                row = cur.fetchone()
                row["handle"] = account["handle"]
                row["platform"] = account["platform"]
                results.append(row)
    return results
