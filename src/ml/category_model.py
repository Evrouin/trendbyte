"""Category model: tech -> category, trained only on reviewed labels.

One document per approved tech: char n-grams (2-4) of its name and aliases plus
word TF-IDF of its recent mention descriptions. Labels come from
``tech_names.category_status = 'approved'`` and never from the model's own output
or from legacy ``category_keywords``. Model output is stored as suggestions only.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Sequence
from typing import Any

import numpy as np
import psycopg
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import classification_report, confusion_matrix, f1_score
from sklearn.model_selection import StratifiedKFold, cross_val_predict
from sklearn.pipeline import FeatureUnion, Pipeline
from sklearn.preprocessing import FunctionTransformer

from src.infra.logger import Logger
from src.ml.registry import ModelRegistry, dump_joblib, load_joblib, should_promote

logger = Logger.get(__name__)

MODEL_NAME = "category"
MAX_FOLDS = 5
DEFAULT_MAX_DESCRIPTIONS = 20
DESCRIPTION_CHARS = 500
DESCRIPTION_WINDOW_DAYS = 180

# A document is a (name_text, description_text) pair; the transformer picks a column.
Doc = tuple[str, str]


def make_doc(names: Sequence[str], descriptions: Sequence[str] = ()) -> Doc:
    return (" ".join(n.lower() for n in names if n), " ".join(d for d in descriptions if d))


def _column(index: int) -> FunctionTransformer:
    return FunctionTransformer(_pick, kw_args={"index": index}, validate=False)


def _pick(docs: Any, index: int = 0) -> list[str]:
    return [d[index] for d in docs]


def build_pipeline(use_descriptions: bool, C: float = 10.0) -> Pipeline:  # noqa: N803
    """Name char n-grams, plus description words when any description exists."""
    branches: list[tuple[str, Any]] = [
        (
            "name",
            Pipeline(
                [
                    ("pick", _column(0)),
                    ("tfidf", TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4))),
                ]
            ),
        )
    ]
    if use_descriptions:
        desc_tfidf = TfidfVectorizer(stop_words="english", max_features=5000, sublinear_tf=True)
        branches.append(("desc", Pipeline([("pick", _column(1)), ("tfidf", desc_tfidf)])))
    return Pipeline(
        [
            ("features", FeatureUnion(branches)),
            ("clf", LogisticRegression(class_weight="balanced", max_iter=2000, C=C)),
        ]
    )


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------


def _descriptions(
    conn: psycopg.Connection[Any], tech_ids: list[int], max_descriptions: int
) -> dict[int, list[str]]:
    if not tech_ids:
        return {}
    rows = conn.execute(
        "SELECT tech_id, description FROM ("
        "  SELECT ta.tech_id, LEFT(m.description, %s) AS description,"
        "         ROW_NUMBER() OVER (PARTITION BY ta.tech_id ORDER BY m.collected_at DESC) AS rn"
        "  FROM mentions m"
        "  JOIN tech_aliases ta ON ta.alias = LOWER(m.name) AND ta.status = 'approved'"
        "  WHERE ta.tech_id = ANY(%s) AND m.description IS NOT NULL AND m.description <> ''"
        "    AND m.collected_at > NOW() - make_interval(days => %s)"
        ") x WHERE rn <= %s",
        (DESCRIPTION_CHARS, tech_ids, DESCRIPTION_WINDOW_DAYS, max_descriptions),
    ).fetchall()
    out: dict[int, list[str]] = {}
    for tech_id, desc in rows:
        out.setdefault(int(tech_id), []).append(str(desc))
    return out


def load_techs(
    conn: psycopg.Connection[Any], *, labeled: bool, max_descriptions: int
) -> tuple[list[int], list[Doc], list[str]]:
    """Approved techs with (labeled) or without (not labeled) an approved category."""
    cond = (
        "t.category_status = 'approved' AND t.category_id IS NOT NULL"
        if labeled
        else "t.category_status IS DISTINCT FROM 'approved'"
    )
    rows = conn.execute(
        "SELECT t.id, t.canonical_name, COALESCE(c.name, ''),"
        "       COALESCE(ARRAY_AGG(ta.alias ORDER BY ta.alias), '{}')"
        " FROM tech_names t"
        " JOIN tech_aliases ta ON ta.tech_id = t.id AND ta.status = 'approved'"
        " LEFT JOIN categories c ON c.id = t.category_id"
        f" WHERE {cond}"  # noqa: S608
        " GROUP BY t.id, t.canonical_name, c.name ORDER BY t.id"
    ).fetchall()
    ids = [int(r[0]) for r in rows]
    descs = _descriptions(conn, ids, max_descriptions)
    docs = [make_doc([r[1], *r[3]], descs.get(int(r[0]), [])) for r in rows]
    return ids, docs, [str(r[2]) for r in rows]


# ---------------------------------------------------------------------------
# Training
# ---------------------------------------------------------------------------


def evaluate(docs: list[Doc], labels: list[str], use_descriptions: bool) -> dict[str, Any]:
    """Stratified k-fold CV (k <= 5, reduced for small classes) and majority baseline.

    Classes with a single example cannot be stratified; they are left out of the
    evaluation but still used for the final fit.
    """
    counts = Counter(labels)
    keep = [i for i, y in enumerate(labels) if counts[y] >= 2]
    if len({labels[i] for i in keep}) < 2:
        return {"n_folds": 0}
    X = [docs[i] for i in keep]  # noqa: N806
    y = np.array([labels[i] for i in keep])
    folds = min(MAX_FOLDS, min(Counter(y.tolist()).values()))
    cv = StratifiedKFold(n_splits=folds, shuffle=True, random_state=0)
    pred = cross_val_predict(build_pipeline(use_descriptions), X, y, cv=cv)
    classes = sorted(set(y.tolist()))
    majority = Counter(y.tolist()).most_common(1)[0][0]
    baseline = f1_score(
        y, np.full(len(y), majority), labels=classes, average="macro", zero_division=0
    )
    report = classification_report(y, pred, labels=classes, output_dict=True, zero_division=0)
    return {
        "n_folds": folds,
        "macro_f1": float(f1_score(y, pred, labels=classes, average="macro", zero_division=0)),
        "accuracy": float(np.mean(pred == y)),
        "baseline_macro_f1": float(baseline),
        "majority_class": majority,
        "per_class": {c: report[c] for c in classes},
        "confusion_matrix": {
            "labels": classes,
            "matrix": confusion_matrix(y, pred, labels=classes).tolist(),
        },
        "n_evaluated": len(y),
    }


def train_category(
    database_url: str, max_descriptions: int = DEFAULT_MAX_DESCRIPTIONS
) -> dict[str, Any]:
    """Train on reviewed labels, register as ``category`` and promote if it wins."""
    with psycopg.connect(database_url) as conn:
        _, docs, labels = load_techs(conn, labeled=True, max_descriptions=max_descriptions)
    if len(set(labels)) < 2:
        raise RuntimeError(f"need reviewed labels in at least 2 categories, got {len(docs)} techs")

    use_desc = any(d[1] for d in docs)
    metrics = evaluate(docs, labels, use_desc)
    metrics["n_samples"] = len(docs)
    metrics["class_counts"] = dict(Counter(labels))
    metrics["uses_descriptions"] = use_desc

    model = build_pipeline(use_desc).fit(docs, labels)
    registry = ModelRegistry(database_url)
    version = registry.save(
        MODEL_NAME,
        dump_joblib(model),
        "joblib",
        metrics,
        params={"max_descriptions": max_descriptions, "uses_descriptions": use_desc},
        notes="reviewed labels, name char n-grams + description tfidf",
    )

    active = registry.get_active(MODEL_NAME)
    baselines = (
        [{"macro_f1": metrics["baseline_macro_f1"]}] if "baseline_macro_f1" in metrics else []
    )
    promoted = should_promote(metrics, active.metrics if active else None, baselines, "macro_f1")
    if promoted:
        registry.promote(MODEL_NAME, version)
    logger.info(
        "Category model v%d macro_f1=%s promoted=%s", version, metrics.get("macro_f1"), promoted
    )
    return {"version": version, "promoted": promoted, **metrics}


# ---------------------------------------------------------------------------
# Suggestions
# ---------------------------------------------------------------------------


def suggest_categories(
    database_url: str,
    min_confidence: float = 0.5,
    max_descriptions: int = DEFAULT_MAX_DESCRIPTIONS,
) -> int:
    """Score approved techs lacking an approved category; upsert suggestions only.

    Never writes ``tech_names`` or ``category_keywords``. Returns rows upserted.
    """
    registry = ModelRegistry(database_url)
    active = registry.get_active(MODEL_NAME)
    if active is None:
        return 0
    model = load_joblib(active.artifact)
    with psycopg.connect(database_url) as conn:
        ids, docs, _ = load_techs(conn, labeled=False, max_descriptions=max_descriptions)
        if not ids:
            return 0
        proba = model.predict_proba(docs)
        classes = [str(c) for c in model.classes_]
        cat_ids = {
            str(n): int(i) for n, i in conn.execute("SELECT name, id FROM categories").fetchall()
        }
        count = 0
        for tech_id, row in zip(ids, proba, strict=True):
            best = int(np.argmax(row))
            confidence = float(row[best])
            category_id = cat_ids.get(classes[best])
            if confidence < min_confidence or category_id is None:
                continue
            conn.execute(
                "INSERT INTO category_suggestions"
                " (tech_id, category_id, confidence, model_version, created_at)"
                " VALUES (%s, %s, %s, %s, NOW())"
                " ON CONFLICT (tech_id) DO UPDATE SET category_id = EXCLUDED.category_id,"
                " confidence = EXCLUDED.confidence, model_version = EXCLUDED.model_version,"
                " created_at = NOW()",
                (tech_id, category_id, confidence, active.version),
            )
            count += 1
        conn.commit()
    return count


def main(argv: Sequence[str] | None = None) -> int:
    from src.infra.config import Config

    parser = argparse.ArgumentParser(description="Train the category model / write suggestions")
    parser.add_argument("command", choices=["train", "suggest"])
    parser.add_argument("--min-confidence", type=float, default=0.5)
    args = parser.parse_args(argv)
    url = Config.from_env().database_url
    if args.command == "train":
        result = train_category(url)
        print(json.dumps({k: result[k] for k in ("version", "promoted", "macro_f1")}))
    else:
        print(suggest_categories(url, args.min_confidence))
    return 0


if __name__ == "__main__":
    sys.exit(main())
