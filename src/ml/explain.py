"""Plain-language explanations and strength labels for predictions. Pure functions.

Model rows are explained from the stored feature vector (keys = `FEATURE_NAMES` in
`src/features/trend_dataset.py`). Rule rows are explained from their `signals`.
A reason is only produced when the numbers support it.

Feature meanings used here:
  c7, c28      mentions in the last 7 / 28 days
  frac7_28     c7 / c28, so c7 relative to its 4-week weekly average is 4 * frac7_28
  g3           (c3 + 1) / (mentions in the 3 days before those + 1)
  nsrc7        distinct sources with a mention in the last 7 days
  pct_mean7    mean engagement percentile (0..1, within each source) of last week's posts
  days_since_first  days since the tech was first seen in the stats
  npm_dl7_ratio, pypi_dl7_ratio  last week's downloads / the weekly average of the 28 days before
  stars_gain7  GitHub stars gained over the last 7 days
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

MAX_REASONS = 4

# Confidence labels for model rows: r = probability / base_rate (how many times
# likelier than a random candidate). high >= 2.5x, medium >= 1x, else low.
HIGH_LIFT = 2.5
MEDIUM_LIFT = 1.0
# Used when no active model reports a base rate.
DEFAULT_BASE_RATE = 0.1
# Rule rows carry fixed confidences (0.4 / 0.6); label by the raw value.
RULE_HIGH = 0.6
RULE_MEDIUM = 0.4

# Reason thresholds.
MIN_SURGE = 1.5  # this week vs 4-week weekly average
MIN_SOURCES = 2
MAX_NEW_DAYS = 30
MIN_GROWTH = 1.5  # last 3 days vs the 3 days before
MIN_C3 = 2
MIN_ENGAGEMENT_PCT = 0.8


def _num(features: Mapping[str, Any], key: str) -> float:
    v = features.get(key)
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else 0.0


ESTABLISHED_DAYS = 60
NEW_DAYS = 30


def _days(n: int) -> str:
    return "1 day" if n == 1 else f"{n} days"


def reasons_from_features(features: Mapping[str, Any] | None) -> list[str]:
    """Up to 4 reasons, strongest first. May return fewer when the data supports fewer."""
    if not features:
        return []
    c7, c28 = _num(features, "c7"), _num(features, "c28")
    scored: list[tuple[float, str]] = []

    if c7 > 0 and c28 > 0:
        ratio = 4 * c7 / c28
        if ratio >= MIN_SURGE:
            scored.append(
                (min(ratio / 4, 1.0), f"Mentions this week are {ratio:.1f}x its 4-week average")
            )

    nsrc = int(_num(features, "nsrc7"))
    if nsrc >= MIN_SOURCES:
        scored.append((min(nsrc / 4, 1.0) * 0.9, f"Discussed on {nsrc} sources this week"))

    first = features.get("days_since_first")
    if c7 > 0 and isinstance(first, int | float) and 0 <= first <= MAX_NEW_DAYS:
        d = int(first)
        scored.append((0.8 - d / 100, f"New: first seen {_days(d)} ago"))

    g3 = _num(features, "g3")
    if _num(features, "c3") >= MIN_C3 and g3 >= MIN_GROWTH:
        scored.append(
            (
                min((g3 - 1) / 3, 1.0) * 0.85,
                f"Mentions up {round((g3 - 1) * 100)}% vs the previous 3 days",
            )
        )

    pct = _num(features, "pct_mean7")
    if c7 > 0 and pct >= MIN_ENGAGEMENT_PCT:
        scored.append((pct * 0.6, "High engagement on its posts"))

    scored.sort(key=lambda s: -s[0])
    return [text for _, text in scored[:MAX_REASONS]]


# Reasons from a linear model's own contributions (coef * transformed value, in logit units).
MIN_CONTRIBUTION = 0.05
MAX_MODEL_REASONS = 3
MIN_SUPPORTED_GROWTH = 1.25  # g3 / g7 must show at least +25% to say "up"
MIN_FRACTION_THIS_WEEK = 0.5
MIN_ABOVE_AVERAGE_PCT = 0.6
SOURCE_LABELS = {
    "arxiv": "arXiv",
    "devto": "DEV",
    "github": "GitHub",
    "github_trending": "GitHub Trending",
    "hackernews": "Hacker News",
    "lobsters": "Lobsters",
    "mastodon": "Mastodon",
    "reddit": "Reddit",
    "stackoverflow": "Stack Overflow",
}

DOWNLOAD_LABELS = {"npm_dl7_ratio": "npm", "pypi_dl7_ratio": "PyPI"}


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _feature_reason(name: str, f: Mapping[str, Any]) -> str | None:
    """Plain-language text for one feature, or None when its raw value does not support it."""
    v = _num(f, name)
    if name == "c7" and v >= 1:
        return f"{_plural(int(v), 'mention', 'mentions')} this week"
    if name == "nsrc7" and v >= MIN_SOURCES:
        return f"Discussed on {int(v)} sources this week"
    if name in ("g3", "g7") and v >= MIN_SUPPORTED_GROWTH:
        span = "the last 3 days" if name == "g3" else "the last week"
        return f"Mentions up {round((v - 1) * 100)}% in {span}"
    if name == "frac7_28" and v >= MIN_FRACTION_THIS_WEEK and _num(f, "c28") > 0:
        return "Most of its last-month mentions came this week"
    if name == "pct_mean7" and v >= MIN_ABOVE_AVERAGE_PCT and _num(f, "c7") > 0:
        return "Its posts get above-average engagement"
    if name == "days_since_first" and f.get(name) is not None and v >= 0:
        days = int(f[name])
        if days >= ESTABLISHED_DAYS:
            return f"Established: tracked for {days // 30} months"
        if days < NEW_DAYS:
            return f"New: first seen {_days(days)} ago"
        return None
    if name == "max_stars28" and v >= 1:
        return f"Repo with {int(v):,} stars"
    if name.startswith("src7_") and v >= 1 and name[5:] in SOURCE_LABELS:
        return f"Active on {SOURCE_LABELS[name[5:]]}"
    if name in DOWNLOAD_LABELS and v >= MIN_SUPPORTED_GROWTH:
        return f"{DOWNLOAD_LABELS[name]} downloads up {round((v - 1) * 100)}% this week vs its monthly average"
    if name == "stars_gain7" and v >= 1:
        n = int(v)
        return f"{n:,} new GitHub {'star' if n == 1 else 'stars'} this week"
    return None


def reasons_from_contributions(
    features: Mapping[str, Any] | None, contributions: Mapping[str, float]
) -> list[str]:
    """Up to 3 reasons from the features that pushed the model's score up the most.

    `contributions` maps feature name to coef * transformed value. Only contributions above
    MIN_CONTRIBUTION count, and a feature the template cannot state truthfully from its raw
    value is skipped (the next one takes its place).
    """
    if not features:
        return []
    ranked = sorted(
        ((c, n) for n, c in contributions.items() if c > MIN_CONTRIBUTION), reverse=True
    )
    out: list[str] = []
    for _, name in ranked:
        text = _feature_reason(name, features)
        if text is not None and text not in out:
            out.append(text)
        if len(out) == MAX_MODEL_REASONS:
            break
    return out


_SPIKE = re.compile(r"^spike_(\d+)%?$")
_MULTI = re.compile(r"^multi_source_(\d+)$")


def reasons_from_signals(signals: list[str] | None) -> list[str]:
    """Reasons for rule-based rows. Unknown signals (and 'model') are skipped."""
    out: list[str] = []
    for s in signals or []:
        if s == "new_multi_source":
            out.append("New this week and seen on multiple sources")
        elif m := _SPIKE.match(s):
            out.append(f"Mentions spiked {m.group(1)}%")
        elif m := _MULTI.match(s):
            out.append(f"Discussed on {m.group(1)} sources")
    return out[:MAX_REASONS]


def confidence_label(p: float, base_rate: float | None, *, is_model: bool = True) -> str:
    """'high' | 'medium' | 'low'. Model rows are judged against the base rate."""
    if not is_model:
        return "high" if p >= RULE_HIGH else "medium" if p >= RULE_MEDIUM else "low"
    base = base_rate if base_rate and base_rate > 0 else DEFAULT_BASE_RATE
    r = p / base
    return "high" if r >= HIGH_LIFT else "medium" if r >= MEDIUM_LIFT else "low"
