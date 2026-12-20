"""Is-tech classifier for catalog aliases.

Positives are APPROVED aliases, negatives are REJECTED aliases (human decisions).
Features describe the alias string and how it shows up in mentions. A
logistic regression scores every candidate; ``score_candidates`` stores the
score and auto-approves/auto-rejects only candidates at the extremes. Rejected
aliases are never promoted and a dictionary word is never auto-approved.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
from scipy.sparse import csr_matrix, hstack  # type: ignore[import-untyped]
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import f1_score, precision_score, recall_score, roc_auc_score
from sklearn.model_selection import StratifiedKFold
from sklearn.preprocessing import StandardScaler

from src.infra.logger import Logger
from src.ml.registry import ModelRegistry, dump_joblib, load_joblib, should_promote

logger = Logger.get(__name__)

MODEL_NAME = "is_tech"
WORDLIST_PATH = Path(__file__).parent / "data" / "common_words.txt"
GITHUB_SOURCES = frozenset({"github", "github_trending"})
MIN_PER_CLASS = 5
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+#_\-]*")
_MAX_NGRAM = 3

NUMERIC_FEATURES = [
    "length",
    "n_words",
    "digit_share",
    "has_punct",
    "is_dictionary_word",
    "dictionary_word_share",
    "log_mentions",
    "n_sources",
    "cap_ratio",
    "cooc_share",
    "in_github",
]


@lru_cache(maxsize=1)
def common_words() -> frozenset[str]:
    return frozenset(w.strip() for w in WORDLIST_PATH.read_text().splitlines() if w.strip())


@dataclass
class AliasStats:
    """Mention-derived statistics for one alias."""

    n_mentions: int = 0
    sources: set[str] = field(default_factory=set)
    n_capitalized: int = 0
    n_cooc: int = 0
    in_github: bool = False


@dataclass(frozen=True)
class AliasRow:
    alias: str
    status: str
    features: list[float]


def alias_features(alias: str, stats: AliasStats) -> list[float]:
    """Numeric features, ordered as ``NUMERIC_FEATURES``."""
    words = alias.split()
    dictionary = common_words()
    n_mentions = stats.n_mentions
    return [
        float(len(alias)),
        float(len(words)),
        sum(c.isdigit() for c in alias) / max(len(alias), 1),
        float(any(not c.isalnum() and not c.isspace() for c in alias)),
        float(alias.lower() in dictionary),
        sum(w in dictionary for w in words) / max(len(words), 1),
        math.log1p(n_mentions),
        float(len(stats.sources)),
        stats.n_capitalized / n_mentions if n_mentions else 0.0,
        stats.n_cooc / n_mentions if n_mentions else 0.0,
        float(stats.in_github),
    ]


def _candidate_keys(text: str) -> list[tuple[str, str]]:
    """(lowercase key, original casing) for every 1..3 token window in ``text``."""
    tokens = [t.strip(".,;:!?)(") for t in _TOKEN_RE.findall(text)]
    tokens = [t for t in tokens if t]
    keys: list[tuple[str, str]] = []
    for i in range(len(tokens)):
        for n in range(1, _MAX_NGRAM + 1):
            if i + n > len(tokens):
                break
            raw = " ".join(tokens[i : i + n])
            keys.append((raw.lower(), raw))
    return keys


def collect_stats(
    database_url: str, aliases: set[str], approved: set[str]
) -> dict[str, AliasStats]:
    """Scan mention names/descriptions once and aggregate per-alias statistics."""
    stats: dict[str, AliasStats] = defaultdict(AliasStats)
    with psycopg.connect(database_url) as conn, conn.cursor(name="is_tech_scan") as cur:
        cur.execute("SELECT source, name, COALESCE(description, '') FROM mentions")
        for source, name, description in cur:
            found: dict[str, str] = {}
            for key, raw in _candidate_keys(f"{name} . {description}"):
                if key in aliases and key not in found:
                    found[key] = raw
            for key, raw in found.items():
                st = stats[key]
                st.n_mentions += 1
                st.sources.add(source)
                st.n_capitalized += int(raw != raw.lower())
                st.n_cooc += int(any(o != key and o in approved for o in found))
                if source in GITHUB_SOURCES:
                    st.in_github = True
    return stats


def load_alias_rows(database_url: str, statuses: tuple[str, ...]) -> list[AliasRow]:
    with psycopg.connect(database_url) as conn:
        all_rows = conn.execute("SELECT alias, status FROM tech_aliases").fetchall()
    aliases = {str(a).lower() for a, _ in all_rows}
    approved = {str(a).lower() for a, s in all_rows if s == "approved"}
    stats = collect_stats(database_url, aliases, approved)
    return [
        AliasRow(
            str(a).lower(),
            s,
            alias_features(str(a).lower(), stats.get(str(a).lower(), AliasStats())),
        )
        for a, s in all_rows
        if s in statuses
    ]


class IsTechModel:
    """Char n-gram TF-IDF + scaled numeric features -> logistic regression."""

    def __init__(self, c: float = 1.0) -> None:
        self.vectorizer = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4), min_df=1)
        self.scaler = StandardScaler()
        self.clf = LogisticRegression(class_weight="balanced", C=c, max_iter=1000)

    def _matrix(self, rows: list[AliasRow], fit: bool) -> Any:
        text = [r.alias for r in rows]
        num = np.array([r.features for r in rows], dtype=float)
        if fit:
            return hstack(
                [self.vectorizer.fit_transform(text), csr_matrix(self.scaler.fit_transform(num))]
            ).tocsr()
        return hstack(
            [self.vectorizer.transform(text), csr_matrix(self.scaler.transform(num))]
        ).tocsr()

    def fit(self, rows: list[AliasRow], labels: list[int]) -> IsTechModel:
        self.clf.fit(self._matrix(rows, fit=True), labels)
        return self

    def predict_proba(self, rows: list[AliasRow]) -> np.ndarray:
        """Probability that each alias is a real tech name."""
        if not rows:
            return np.zeros(0)
        return np.asarray(self.clf.predict_proba(self._matrix(rows, fit=False))[:, 1])


def cross_validate(rows: list[AliasRow], labels: list[int], seed: int = 0) -> dict[str, float]:
    """Stratified CV precision/recall/F1/ROC-AUC (positive class = tech)."""
    y = np.array(labels)
    n_splits = max(2, min(5, int(min(y.sum(), len(y) - y.sum()))))
    skf = StratifiedKFold(n_splits=n_splits, shuffle=True, random_state=seed)
    probs = np.zeros(len(y))
    for train_idx, test_idx in skf.split(np.zeros(len(y)), y):
        model = IsTechModel().fit([rows[i] for i in train_idx], [labels[i] for i in train_idx])
        probs[test_idx] = model.predict_proba([rows[i] for i in test_idx])
    pred = (probs >= 0.5).astype(int)
    return {
        "precision": float(precision_score(y, pred, zero_division=0)),
        "recall": float(recall_score(y, pred, zero_division=0)),
        "f1": float(f1_score(y, pred, zero_division=0)),
        "roc_auc": float(roc_auc_score(y, probs)),
        "n_folds": float(n_splits),
    }


def train_is_tech(database_url: str) -> dict[str, Any]:
    """Train on approved (1) vs rejected (0) aliases, register, promote if better.

    After promotion the candidates are scored (scores only; no status changes).
    Call ``score_candidates`` to apply the auto-approve/auto-reject thresholds.
    """
    rows = load_alias_rows(database_url, ("approved", "rejected"))
    labels = [1 if r.status == "approved" else 0 for r in rows]
    n_pos, n_neg = sum(labels), len(labels) - sum(labels)
    if min(n_pos, n_neg) < MIN_PER_CLASS:
        return {
            "status": "skipped",
            "reason": "insufficient labels",
            "n_pos": n_pos,
            "n_neg": n_neg,
        }

    metrics = cross_validate(rows, labels)
    metrics.update({"n_pos": float(n_pos), "n_neg": float(n_neg)})
    model = IsTechModel().fit(rows, labels)

    registry = ModelRegistry(database_url)
    active = registry.get_active(MODEL_NAME)
    version = registry.save(
        MODEL_NAME,
        dump_joblib(model),
        "joblib",
        metrics,
        params={"features": NUMERIC_FEATURES},
        notes="logistic regression; positives approved, negatives rejected",
    )
    promoted = should_promote(
        metrics, active.metrics if active else None, [{"roc_auc": 0.5}], "roc_auc"
    )
    if promoted:
        registry.promote(MODEL_NAME, version)
    result: dict[str, Any] = {
        "status": "promoted" if promoted else "registered",
        "version": version,
        "metrics": metrics,
        "promoted": promoted,
    }
    if registry.active_version(MODEL_NAME) is not None:
        result["scored"] = score_candidates(database_url, apply_thresholds=False)
    logger.info("is_tech v%d roc_auc=%.3f promoted=%s", version, metrics["roc_auc"], promoted)
    return result


def decide(
    score: float, is_dictionary_word: bool, auto_approve: float, auto_reject: float
) -> str | None:
    """New status for a candidate with this score, or None to leave it for review."""
    if score >= auto_approve and not is_dictionary_word:
        return "approved"
    if score <= auto_reject:
        return "rejected"
    return None


def score_candidates(
    database_url: str,
    auto_approve: float = 0.95,
    auto_reject: float = 0.05,
    apply_thresholds: bool = True,
) -> dict[str, int]:
    """Score every candidate alias with the active model and apply the thresholds.

    Only rows whose status is still ``candidate`` are ever changed; rejected and
    approved aliases keep their status. ``source`` is untouched.
    """
    if not 0.0 <= auto_reject < auto_approve <= 1.0:
        raise ValueError("require 0 <= auto_reject < auto_approve <= 1")
    registry = ModelRegistry(database_url)
    active = registry.load_active(MODEL_NAME)
    if active is None:
        raise RuntimeError("no active is_tech model; run train_is_tech first")
    model: IsTechModel = load_joblib(active.artifact)
    version = f"{MODEL_NAME}-v{active.version}"

    rows = load_alias_rows(database_url, ("candidate",))
    scores = model.predict_proba(rows)
    counts = {"scored": len(rows), "approved": 0, "rejected": 0, "queued": 0}
    dictionary = common_words()
    with psycopg.connect(database_url) as conn:
        for row, score in zip(rows, scores, strict=True):
            conn.execute(
                "UPDATE tech_aliases SET model_score = %s, scored_at = NOW(), score_version = %s"
                " WHERE lower(alias) = %s",
                (float(score), version, row.alias),
            )
            new = (
                decide(float(score), row.alias in dictionary, auto_approve, auto_reject)
                if apply_thresholds
                else None
            )
            if new is None:
                counts["queued"] += 1
                continue
            changed = conn.execute(
                "UPDATE tech_aliases SET status = %s, reviewed_at = NOW(), review_note = %s"
                " WHERE lower(alias) = %s AND status = 'candidate'",
                (new, f"auto:{version} score={score:.3f}", row.alias),
            ).rowcount
            if changed:
                counts[new] += 1
            else:
                counts["queued"] += 1
    return counts
