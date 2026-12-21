"""Correlation detection — finds techs that trend together."""

from __future__ import annotations

import numpy as np

from src.features.daily_stats import feed_established
from src.infra.db_pool import sync_connection


def find_correlations(min_correlation: float = 0.5, min_weeks: int = 4) -> list[dict]:
    """Find correlated tech pairs from weekly mention counts of approved techs.

    Counts come from `mention_tech` (the resolved tech of each mention), so junk names that
    were never approved cannot appear and alias spellings are merged under the canonical name.
    """
    with sync_connection() as conn:
        rows = conn.execute(
            "SELECT LOWER(tn.canonical_name) AS name, "
            "DATE_TRUNC('week', m.collected_at) AS week, "
            "COUNT(DISTINCT m.id) AS cnt "
            "FROM mention_tech mt "
            "JOIN mentions m ON m.id = mt.mention_id "
            "JOIN tech_names tn ON tn.id = mt.tech_id "
            "LEFT JOIN feeds f ON f.feed = m.feed "
            "WHERE EXISTS (SELECT 1 FROM tech_aliases ta "
            "WHERE ta.tech_id = tn.id AND ta.status = 'approved') "
            "AND " + feed_established("((m.collected_at AT TIME ZONE 'UTC')::date)") + " "
            "GROUP BY LOWER(tn.canonical_name), DATE_TRUNC('week', m.collected_at) "
            "ORDER BY week"
        ).fetchall()

    if not rows:
        return []

    # Build matrix: weeks x techs
    weeks_set: list[str] = sorted({str(r["week"]) for r in rows})
    techs: list[str] = sorted({r["name"] for r in rows})
    week_idx = {w: i for i, w in enumerate(weeks_set)}
    tech_idx = {t: i for i, t in enumerate(techs)}

    matrix = np.zeros((len(weeks_set), len(techs)))
    for r in rows:
        matrix[week_idx[str(r["week"])], tech_idx[r["name"]]] = int(r["cnt"])

    return compute_correlations(matrix, techs, min_correlation, min_weeks)


def compute_correlations(
    matrix: np.ndarray, techs: list[str], min_correlation: float, min_weeks: int
) -> list[dict]:
    """Correlate every pair of columns (techs) of a weeks x techs count matrix.

    Pearson is computed over all weeks. A pair needs at least ``min_weeks`` weeks
    where both techs have mentions, and constant columns are skipped.
    """
    varying = np.flatnonzero(matrix.max(axis=0) != matrix.min(axis=0))
    if len(varying) < 2:
        return []
    sub = matrix[:, varying]
    present = (sub > 0).astype(np.float64)
    co_counts = present.T @ present
    corr = np.corrcoef(sub, rowvar=False)

    eligible = (co_counts >= min_weeks) & (corr > min_correlation)
    rows, cols = np.nonzero(np.triu(eligible, k=1))  # row-major: same order as nested loops

    results = [
        {
            "tech_a": techs[varying[a]],
            "tech_b": techs[varying[b]],
            "correlation": round(float(corr[a, b]), 4),
            "co_occurrences": int(co_counts[a, b]),
        }
        for a, b in zip(rows.tolist(), cols.tolist(), strict=True)
    ]
    results.sort(key=lambda x: x["correlation"], reverse=True)
    return results
