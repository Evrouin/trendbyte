"""Plain-language description of how scores, labels and predictions are made."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from psycopg import AsyncConnection

from src.analysis import emergence
from src.score_version import CURRENT_SCORE_VERSION
from src.transparency import coverage as cov_mod
from src.transparency.track_record import HIT_DEFINITION, HORIZON

SOURCE_DESCRIPTIONS: dict[str, str] = {
    "hackernews": "Hacker News stories and comments.",
    "reddit": "Posts from programming subreddits.",
    "devto": "Articles on DEV Community.",
    "lobsters": "Lobsters link aggregator stories.",
    "stackoverflow": "Stack Overflow questions.",
    "mastodon": "Public Mastodon posts about technology.",
    "github": "GitHub repositories.",
    "github_trending": "Repositories on GitHub Trending.",
    "arxiv": "arXiv paper abstracts.",
}

CATEGORY_EXPLANATION = (
    "A category is labelled limited data when fewer than "
    f"{cov_mod.MIN_ACTIVE_TECHS_30D} of its technologies were mentioned in the last 30 days, "
    f"or when it had fewer than {cov_mod.MIN_MENTIONS_30D} linked mentions in that time. "
    "Limited data does not mean the category is broken: our sources cover some topics "
    "(for example programming languages) far more than others (for example gaming, security "
    "or crypto), so few trends can be scored there. Coverage grows as sources are added."
)

REVIEW_PROCESS = (
    "A technology name is counted in scores, trends and predictions only after it is approved. "
    "New names found in the data start as candidates. A model can rank candidates, but a person "
    "approves or rejects each one. Rejected names are never shown. The counts here are of "
    "aliases (the spellings that map a mention to a technology)."
)

# Metrics shown per model. Trend metrics are read from its held-out test result (under the label the model was trained on).
_SELECTED: dict[str, tuple[str, ...]] = {
    "trend": ("pr_auc", "precision_at_10", "roc_auc", "prevalence"),
    "category": ("macro_f1",),
    "is_tech": ("f1",),
    "ner": ("f1",),
}
_BASELINE_KEYS = ("pr_auc", "precision_at_10", "roc_auc", "prevalence")


def _num(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value):
        return round(float(value), 4)
    return None


def _pick(source: Any, keys: tuple[str, ...]) -> dict[str, float | None]:
    data = source if isinstance(source, dict) else {}
    return {k: _num(data.get(k)) for k in keys}


def select_metrics(name: str, metrics: dict[str, Any] | None) -> dict[str, float | None]:
    metrics = metrics or {}
    source = metrics.get(metrics.get("label") or "A") if name == "trend" else metrics
    return _pick(source, _SELECTED.get(name, ()))


def score_description() -> dict[str, Any]:
    c = emergence
    formula = (
        f"For each approved technology, compare its discussion mentions in the last "
        f"{c.RECENT_DAYS} days (r) with its weekly average over the {c.BASELINE_DAYS} days "
        f"before that (baseline b). The baseline is rescaled by how much total volume across "
        f"all technologies changed, so a general increase in collection does not count as "
        f"growth. lift = log2((r + {c.SMOOTHING:g}) / (b + {c.SMOOTHING:g})). "
        f"volume = r / (r + {c.VOLUME_HALF:g}), which discounts small counts. "
        f"diversity = 0.5 + 0.5 * min(sources, {c.DIVERSITY_FULL}) / {c.DIVERSITY_FULL}. "
        f"quality = 0.5 + 0.5 * the mentions-weighted mean of the per-source score percentile. "
        f"raw = max(lift, 0) * volume * diversity * quality, and "
        f"score = 100 * (1 - exp(-raw / {c.SCALE:g})), a number from 0 to 100. "
        f"A technology is scored only with at least {c.MIN_RECENT} mentions in the last "
        f"{c.RECENT_DAYS} days on at least {c.MIN_ACTIVE_DAYS} different days. "
        f"Growth % compares the last {c.RECENT_DAYS} days with the {c.RECENT_DAYS} days before, "
        f"capped at +/-{c.GROWTH_CLAMP:g}."
    )
    return {
        "version": CURRENT_SCORE_VERSION,
        "name": "emergence",
        "formula": formula,
        "constants": {
            "recent_days": c.RECENT_DAYS,
            "baseline_days": c.BASELINE_DAYS,
            "smoothing": c.SMOOTHING,
            "volume_half": c.VOLUME_HALF,
            "min_recent": c.MIN_RECENT,
            "min_active_days": c.MIN_ACTIVE_DAYS,
            "diversity_full": c.DIVERSITY_FULL,
            "scale": c.SCALE,
            "growth_clamp": c.GROWTH_CLAMP,
        },
    }


def label_definitions() -> dict[str, Any]:
    return {
        "horizon_days": HORIZON,
        "hit": HIT_DEFINITION,
        "trend_model_labels": {
            "B": (
                f"The technology enters the top 10 of the emergence trends in the next "
                f"{HORIZON} days after not being there in the last {HORIZON} days. It is "
                f"unknown, and left out of training and scoring, when fewer than 4 days in "
                f"either window have trend data. The trend model is trained and scored on this "
                f"label, and its track record uses the same definition."
            ),
            "A": (
                f"Mentions in the next {HORIZON} days are at least twice the mentions in the "
                f"last {HORIZON} days, and at least 3. Older trend models were trained on this "
                f"label; it is still reported as secondary information."
            ),
        },
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


async def build_methodology(
    conn: AsyncConnection[dict[str, Any]], predictions_source: str
) -> dict[str, Any]:
    cur = await conn.execute(
        "SELECT name, version, metrics, created_at, is_active FROM model_registry "
        "WHERE is_active ORDER BY name"
    )
    registry = await cur.fetchall()
    models = [
        {
            "name": r["name"],
            "version": r["version"],
            "metrics": select_metrics(r["name"], r["metrics"]),
            "created_at": _iso(r["created_at"]),
            "is_active": r["is_active"],
        }
        for r in registry
    ]
    trend_metrics = next((r["metrics"] or {} for r in registry if r["name"] == "trend"), {})
    baselines = {
        name: _pick(values, _BASELINE_KEYS)
        for name, values in (
            trend_metrics.get(f"baselines_{trend_metrics.get('label') or 'A'}") or {}
        ).items()
    }

    cur = await conn.execute(
        "SELECT source, MAX(collected_at) AS last_at, "
        "COUNT(*) FILTER (WHERE collected_at > NOW() - INTERVAL '14 days') AS mentions_14d "
        "FROM mentions GROUP BY source"
    )
    seen = {r["source"]: r for r in await cur.fetchall()}
    sources = [
        {
            "name": name,
            "description": SOURCE_DESCRIPTIONS.get(name, ""),
            "last_at": _iso(seen[name]["last_at"]) if name in seen else None,
            "mentions_14d": seen[name]["mentions_14d"] if name in seen else 0,
        }
        for name in sorted(set(seen) | set(SOURCE_DESCRIPTIONS))
    ]

    cur = await conn.execute(
        "SELECT (SELECT MIN(collected_at)::date FROM mentions) AS mentions_since, "
        "(SELECT MIN(day) FROM tech_daily_stats) AS stats_since, "
        "(SELECT MIN(calculated_at)::date FROM trends WHERE score_version = %s) AS v2_since",
        (CURRENT_SCORE_VERSION,),
    )
    cov = await cur.fetchone() or {}
    cur = await conn.execute("SELECT status, COUNT(*) AS n FROM tech_aliases GROUP BY status")
    review = {r["status"]: r["n"] for r in await cur.fetchall()}

    def day(key: str) -> str | None:
        return cov[key].isoformat() if cov.get(key) else None

    return {
        "score": score_description(),
        "labels": label_definitions(),
        "predictions": {"source": predictions_source, "models": models, "baselines": baselines},
        "sources": sources,
        "coverage": {
            "mentions_since": day("mentions_since"),
            "stats_since": day("stats_since"),
            "trends_v2_since": day("v2_since"),
        },
        "categories": {
            "thresholds": {
                "min_active_techs_30d": cov_mod.MIN_ACTIVE_TECHS_30D,
                "min_mentions_30d": cov_mod.MIN_MENTIONS_30D,
            },
            "explanation": CATEGORY_EXPLANATION,
            "coverage": await cov_mod.category_coverage(conn),
        },
        "review": {
            "approved": review.get("approved", 0),
            "candidate": review.get("candidate", 0),
            "rejected": review.get("rejected", 0),
            "process": REVIEW_PROCESS,
        },
    }
