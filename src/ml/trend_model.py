"""Train, evaluate, register and apply the trend model (label B: "enters the emerging top 10").

Label A ("mentions double") is still computed and reported as secondary metrics.
Rows whose label B is unknown (too few days with trends data) are dropped everywhere.

Time-based split, oldest to newest:  core | gap | validation | gap | test
- core: fits the candidate models (C picked on validation for the logistic regression).
- validation: fits the sigmoid calibrator on the frozen model.
- test: the last ~25% of days; every metric reported comes from here.
A 7-day gap separates the blocks so label windows never overlap.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from typing import Any

import numpy as np
import numpy.typing as npt
import psycopg
from sklearn.calibration import CalibratedClassifierCV
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.frozen import FrozenEstimator
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score
from sklearn.pipeline import Pipeline, make_pipeline
from sklearn.preprocessing import FunctionTransformer, StandardScaler

from src.features.trend_dataset import FEATURE_NAMES, HISTORY_DAYS, LabelB, build_dataset
from src.infra.logger import Logger
from src.ml.baselines import count7_score, evaluate, random_score, rule_score
from src.ml.explain import reasons_from_contributions, reasons_from_features
from src.ml.registry import ModelRegistry, dump_joblib, load_joblib, should_promote

logger = Logger.get(__name__)

MODEL_NAME = "trend"
HORIZON = 7
GAP_DAYS = 7
TEST_FRACTION = 0.25
VAL_FRACTION = 0.2
MIN_ROWS = 200
MIN_POSITIVES = 20
MIN_VAL_POSITIVES = 5
C_GRID = (0.03, 0.1, 0.3, 1.0)

FloatArray = npt.NDArray[np.float64]
IntArray = npt.NDArray[np.int64]


def _make_lr(c: float) -> Pipeline:
    """log1p on counts/ratios (all but sentiment, which can be negative) -> scale -> LR."""
    log_cols = [i for i, n in enumerate(FEATURE_NAMES) if n != "sentiment_mean"]
    pre = ColumnTransformer(
        [("log", FunctionTransformer(np.log1p), log_cols)], remainder="passthrough"
    )
    return make_pipeline(
        pre,
        StandardScaler(),
        LogisticRegression(C=c, class_weight="balanced", max_iter=2000),
    )


def _make_hgb() -> HistGradientBoostingClassifier:
    return HistGradientBoostingClassifier(
        max_iter=200,
        learning_rate=0.05,
        max_depth=4,
        min_samples_leaf=40,
        l2_regularization=1.0,
        class_weight="balanced",
        random_state=0,
    )


def _calibrate(model: Any, x_val: FloatArray, y_val: IntArray) -> CalibratedClassifierCV:
    cal = CalibratedClassifierCV(FrozenEstimator(model), method="sigmoid")
    cal.fit(x_val, y_val)
    return cal


def _proba(model: Any, x: FloatArray) -> FloatArray:
    out: FloatArray = model.predict_proba(x)[:, 1]
    return out


def linear_pipeline(model: Any) -> Pipeline | None:
    """The fitted log1p -> scaler -> logistic-regression pipeline inside `model`, else None.

    Unwraps the calibrator (CalibratedClassifierCV -> FrozenEstimator -> pipeline).
    """
    inner = model
    if isinstance(inner, CalibratedClassifierCV):
        inner = inner.calibrated_classifiers_[0].estimator
    if isinstance(inner, FrozenEstimator):
        inner = inner.estimator
    if isinstance(inner, Pipeline) and isinstance(inner[-1], LogisticRegression):
        return inner
    return None


def linear_contributions(pipe: Pipeline, x: FloatArray) -> FloatArray:
    """Per-feature logit contributions coef_i * transformed_x_i, one row per input row.

    Each row sums to `pipe.decision_function(x) - intercept`.
    """
    z = np.asarray(pipe[:-1].transform(x), dtype=np.float64)
    coef = np.asarray(pipe[-1].coef_[0], dtype=np.float64)
    out: FloatArray = z * coef
    return out


def _clean(value: Any) -> Any:
    """Replace NaN/inf with None so the value is valid JSON for Postgres."""
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def split_days(days: list[date]) -> tuple[list[date], list[date], list[date]]:
    """(core, validation, test) day lists, separated by GAP_DAYS."""
    uniq = sorted(set(days))
    n_test = max(1, round(len(uniq) * TEST_FRACTION))
    test = uniq[-n_test:]
    trainval = [d for d in uniq if d < test[0] - timedelta(days=GAP_DAYS)]
    n_val = max(1, round(len(trainval) * VAL_FRACTION))
    if len(trainval) <= n_val:
        return trainval, [], test
    val = trainval[-n_val:]
    core = [d for d in trainval if d < val[0] - timedelta(days=GAP_DAYS)]
    return core, val, test


def default_range(conn: psycopg.Connection[Any]) -> tuple[date, date]:
    """(first day with 28 days of stats history, yesterday)."""
    row = conn.execute("SELECT MIN(day) FROM tech_daily_stats").fetchone()
    if not row or row[0] is None:
        raise ValueError("tech_daily_stats is empty; build daily stats first")
    return row[0] + timedelta(days=HISTORY_DAYS - 1), datetime.now(UTC).date() - timedelta(days=1)


def _mask(keys_days: list[date], wanted: list[date]) -> npt.NDArray[np.bool_]:
    s = set(wanted)
    return np.array([d in s for d in keys_days], dtype=bool)


def _require(name: str, y: IntArray) -> None:
    if len(y) < MIN_ROWS or int(y.sum()) < MIN_POSITIVES:
        raise ValueError(
            f"too little {name} data: {len(y)} rows, {int(y.sum())} positives "
            f"(need >= {MIN_ROWS} rows and >= {MIN_POSITIVES} positives)"
        )


def bundle_matrix(bundle: dict[str, Any], x: FloatArray, names: list[str]) -> FloatArray:
    """The columns of `x` (named `names`) that the bundle was trained on, in its order.

    Lets a model trained on an older, smaller feature set keep scoring after new features
    are appended. Raises ValueError when the bundle needs a feature `names` lacks.
    """
    want = list(bundle["feature_names"])
    if want == list(names):
        return x
    index = {n: i for i, n in enumerate(names)}
    missing = [n for n in want if n not in index]
    if missing:
        raise ValueError(
            f"feature names differ from the ones the model was trained with: {missing}"
        )
    return x[:, [index[n] for n in want]]


def score_bundle(bundle: dict[str, Any], x: FloatArray, names: list[str]) -> FloatArray:
    """Probability of the model's label for each row of `x`, using the bundle's own features."""
    return _proba(bundle["model"], bundle_matrix(bundle, x, names))


def load_active_bundle(database_url: str) -> tuple[int, dict[str, Any]] | None:
    """(version, bundle) of the active `trend` model, or None."""
    reg = ModelRegistry(database_url).load_active(MODEL_NAME)
    if reg is None:
        return None
    bundle = load_joblib(reg.artifact)
    assert isinstance(bundle, dict)
    return reg.version, bundle


def train_trend(
    database_url: str, start: date | None = None, end: date | None = None
) -> dict[str, Any]:
    """Train on label B, register as `trend`, promote only if it beats active and baselines.

    Promotion compares B PR-AUC on the shared test window: the active model is re-scored
    there whatever label it was trained on.

    Raises ValueError when there is too little data to train or evaluate.
    """
    with psycopg.connect(database_url) as conn:
        d_start, d_end = default_range(conn)
        start, end = start or d_start, end or d_end
        x, y_a, y_b, keys, names = build_dataset(conn, start, end, HORIZON)
    known = y_b != -1
    x, y_a, y_b = x[known], y_a[known], y_b[known]
    keys = [k for k, ok in zip(keys, known, strict=True) if ok]
    days = [d for _, d in keys]
    if not days:
        raise ValueError("too little B data: 0 rows, 0 positives (no days with trends data)")
    core, val, test = split_days(days)
    m_core, m_val, m_test = (_mask(days, s) for s in (core, val, test))
    _require("train", y_b[m_core | m_val])
    _require("test", y_b[m_test])
    if int(y_b[m_val].sum()) < MIN_VAL_POSITIVES or len(set(y_b[m_val])) < 2:
        raise ValueError(f"validation slice has < {MIN_VAL_POSITIVES} positives; need more history")

    x_core, y_core, x_val, y_val = x[m_core], y_b[m_core], x[m_val], y_b[m_val]
    if len(set(y_core)) < 2:
        raise ValueError("train period has a single class")
    x_test, ya_test, yb_test = x[m_test], y_a[m_test], y_b[m_test]
    test_days = [d for d, ok in zip(days, m_test, strict=True) if ok]

    best_c = max(
        C_GRID,
        key=lambda c: average_precision_score(
            y_val, _proba(_make_lr(c).fit(x_core, y_core), x_val)
        ),
    )
    candidates: dict[str, Any] = {
        "logreg": _calibrate(_make_lr(best_c).fit(x_core, y_core), x_val, y_val),
        "hgb": _calibrate(_make_hgb().fit(x_core, y_core), x_val, y_val),
    }
    test_pr = {
        k: float(average_precision_score(yb_test, _proba(m, x_test))) for k, m in candidates.items()
    }
    kind = max(test_pr, key=lambda k: test_pr[k])
    model = candidates[kind]
    prob = _proba(model, x_test)

    baselines = {
        "rule": rule_score(x_test),
        "count7": count7_score(x_test),
        "random": random_score(x_test),
    }
    metrics: dict[str, Any] = {
        "label": "B",
        "B": evaluate(yb_test, prob, test_days, probabilistic=True),
        "A": evaluate(ya_test, prob, test_days, probabilistic=True),
        "baselines_B": {k: evaluate(yb_test, s, test_days) for k, s in baselines.items()},
        "baselines_A": {k: evaluate(ya_test, s, test_days) for k, s in baselines.items()},
        "candidates_test_pr_auc": test_pr,
    }

    registry = ModelRegistry(database_url)
    active = load_active_bundle(database_url)
    active_metrics: dict[str, Any] | None = None
    if active is not None:
        try:
            active_prob = score_bundle(active[1], x_test, names)
            active_metrics = evaluate(yb_test, active_prob, test_days, probabilistic=True)
        except ValueError:
            logger.warning("Active trend v%d is incompatible; ignoring it for promotion", active[0])
    promote = should_promote(
        metrics["B"],
        active_metrics,
        [metrics["baselines_B"]["rule"], metrics["baselines_B"]["count7"]],
        key="pr_auc",
    )
    trained_range = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "train_days": [min(core).isoformat(), max(val).isoformat()],
        "test_days": [min(test).isoformat(), max(test).isoformat()],
    }
    bundle = {
        "model": model,
        "kind": kind,
        "feature_names": list(names),
        "label": "B",
        "horizon": HORIZON,
        "trained_range": trained_range,
    }
    saved = {**metrics, "pr_auc": metrics["B"]["pr_auc"], "active_on_test": active_metrics}
    version = registry.save(
        MODEL_NAME,
        dump_joblib(bundle),
        "joblib",
        _clean(saved),
        params={"kind": kind, "C": best_c, "label": "B", "horizon": HORIZON, **trained_range},
        notes="promoted" if promote else "not promoted",
    )
    if promote:
        registry.promote(MODEL_NAME, version)
    logger.info("Trained trend v%d (%s), promoted=%s", version, kind, promote)
    return {
        "version": version,
        "kind": kind,
        "promoted": promote,
        "rows": int(len(y_b)),
        "positives": int(y_b.sum()),
        "trained_range": trained_range,
        "metrics_A": metrics["A"],
        "metrics_B": metrics["B"],
        "baselines_A": metrics["baselines_A"],
        "baselines_B": metrics["baselines_B"],
        "active_on_test": active_metrics,
    }


def shadow_predict(
    database_url: str, day: date | None = None, top_n: int = 20, min_probability: float = 0.0
) -> int:
    """Score `day` with the active trend model and store the top `top_n` as predictions.

    Returns the number of rows written (0 if no model is active). Errors propagate.
    Rows carry model_version 'trend:v<N>', so the API keeps serving rule predictions
    until PREDICTIONS_SOURCE=model.
    """
    from psycopg.types.json import Jsonb

    from src.features.trend_dataset import features_for_day

    active = load_active_bundle(database_url)
    if active is None:
        logger.info("No active trend model; skipping shadow predictions")
        return 0
    version, bundle = active
    day = day or datetime.now(UTC).date()
    written = 0
    with psycopg.connect(database_url) as conn:
        x, keys, names = features_for_day(conn, day)
        if not keys:
            return 0
        bx = bundle_matrix(bundle, x, names)
        prob = _proba(bundle["model"], bx)
        pipe = linear_pipeline(bundle["model"])
        contribs = linear_contributions(pipe, bx) if pipe is not None else None
        contrib_names = list(bundle["feature_names"])
        order = np.argsort(-prob, kind="stable")[:top_n]
        tag = f"trend:v{version}"
        for i in order:
            if prob[i] < min_probability:
                continue
            tech_id = keys[int(i)][0]
            feats = {n: float(v) for n, v in zip(names, x[int(i)], strict=True)}
            # Linear model: reasons from its own contributions. Boosted trees have none, so
            # they use the generic feature template.
            reasons = (
                reasons_from_contributions(
                    feats, dict(zip(contrib_names, contribs[int(i)], strict=True))
                )
                if contribs is not None
                else reasons_from_features(feats)
            )
            row = conn.execute(
                "INSERT INTO predictions (name, confidence, signals, url, model_version, "
                "features, tech_id, reasons) "
                "SELECT canonical_name, %s, ARRAY['model'], '', %s, %s, id, %s FROM tech_names "
                "WHERE id = %s AND NOT EXISTS (SELECT 1 FROM predictions "
                "WHERE tech_id = %s AND model_version = %s "
                "AND predicted_at > NOW() - INTERVAL '1 day') RETURNING id",
                (
                    float(prob[i]),
                    tag,
                    Jsonb(feats),
                    Jsonb(reasons),
                    tech_id,
                    tech_id,
                    tag,
                ),
            ).fetchone()
            written += row is not None
    logger.info("Shadow predictions (%s): %d", tag, written)
    return written


LABEL_VERSION = 2  # label B; NULL on predictions.label_version = legacy label A


def label_predictions(database_url: str, horizon: int = HORIZON) -> int:
    """Label predictions whose horizon has passed, using the dataset's label B.

    Same definition as training (`trend_dataset.LabelB`): a prediction made on day t is 1
    if its tech enters the emergence top 10 in t+1..t+h and was not in it in t-h+1..t.
    Predictions stay unlabeled while B is unknown (fewer than 4 trends days in a window)
    or the stats do not yet reach t+h. Rows without tech_id get one from approved aliases
    first. Rows labeled earlier under label A (label_version NULL) are labeled again, so
    one definition applies. Returns the number of rows labeled.
    """
    labeled = 0
    with psycopg.connect(database_url) as conn:
        conn.execute(
            "UPDATE predictions p SET tech_id = ta.tech_id FROM tech_aliases ta "
            "WHERE p.tech_id IS NULL AND ta.alias = LOWER(p.name) AND ta.status = 'approved'"
        )
        last_row = conn.execute("SELECT MAX(day) FROM tech_daily_stats").fetchone()
        last_day = last_row[0] if last_row else None
        if last_day is None:
            return 0
        today = datetime.now(UTC).date()
        rows = [
            (pid, tech_id, t)
            for pid, tech_id, t in conn.execute(
                "SELECT id, tech_id, (predicted_at AT TIME ZONE 'UTC')::date FROM predictions "
                "WHERE (label IS NULL OR label_version IS NULL) AND tech_id IS NOT NULL "
                "AND status = 'active'"
            ).fetchall()
            if t + timedelta(days=horizon) < today and t + timedelta(days=horizon) <= last_day
        ]
        if not rows:
            return 0
        first = min(t for _, _, t in rows) - timedelta(days=horizon - 1)
        last = max(t for _, _, t in rows) + timedelta(days=horizon)
        label_b = LabelB(conn, first, last, horizon)
        for pid, tech_id, t in rows:
            label = label_b.label_on(tech_id, t)
            if label == -1:
                continue
            conn.execute(
                "UPDATE predictions SET label = %s, labeled_at = NOW(), "
                "outcome = %s, resolved_at = NOW(), label_version = %s WHERE id = %s",
                (label, "trended" if label else "not_trended", LABEL_VERSION, pid),
            )
            labeled += 1
    return labeled
