"""Train, evaluate and register the TECH-only NER model (v2).

The model is a blank English pipeline with a single ``ner`` component trained
on silver labels (see ``ner_data``). It is scored on the hand-labelled gold set
with entity-level precision/recall/F1 and only promoted when it beats both the
active model and the PhraseMatcher-only baseline with precision >= 0.85.
Nothing is written to disk outside a temp directory; models live in the registry.
"""

from __future__ import annotations

import json
import random
import tempfile
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import spacy
from spacy.language import Language
from spacy.scorer import Scorer
from spacy.tokens import Doc
from spacy.training import Example
from spacy.util import fix_random_seed, minibatch

from src.infra.logger import Logger
from src.ml.ner_data import (
    LABEL,
    AliasMatcher,
    build_silver,
    load_catalog,
)
from src.ml.registry import ModelRegistry, pack_dir, should_promote

logger = Logger.get(__name__)

MODEL_NAME = "ner"
ARTIFACT_FORMAT = "spacy-tar"
GOLD_PATH = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "ner_gold.jsonl"
MIN_PRECISION = 0.85
MIN_TRAIN_POSITIVES = 50

GoldRow = tuple[str, list[tuple[int, int]]]


def load_gold(path: Path = GOLD_PATH) -> list[GoldRow]:
    rows: list[GoldRow] = []
    for line in path.read_text().splitlines():
        if line.strip():
            obj = json.loads(line)
            rows.append((obj["text"], [(s, e) for s, e, _ in obj["entities"]]))
    return rows


def _prf(scores: dict[str, Any]) -> dict[str, float]:
    return {
        "precision": float(scores["ents_p"] or 0.0),
        "recall": float(scores["ents_r"] or 0.0),
        "f1": float(scores["ents_f"] or 0.0),
    }


def score_spans(
    nlp: Language, gold: Sequence[GoldRow], predicted: Sequence[list[tuple[int, int]]]
) -> dict[str, float]:
    """Entity-level P/R/F1 (exact span match) of ``predicted`` against gold."""
    examples = []
    for (text, spans), pred_spans in zip(gold, predicted, strict=True):
        ref = Example.from_dict(
            nlp.make_doc(text), {"entities": [(s, e, LABEL) for s, e in spans]}
        ).reference
        pred = Example.from_dict(
            nlp.make_doc(text), {"entities": [(s, e, LABEL) for s, e in pred_spans]}
        ).reference
        examples.append(Example(pred, ref))
    return _prf(Scorer().score(examples))


def evaluate_matcher(matcher: AliasMatcher, gold: Sequence[GoldRow]) -> dict[str, float]:
    """Baseline: the PhraseMatcher-only extractor on the gold set."""
    blank = spacy.blank("en")
    return score_spans(blank, gold, [matcher.find(text) for text, _ in gold])


def evaluate_model(nlp: Language, gold: Sequence[GoldRow]) -> dict[str, float]:
    docs = list(nlp.pipe(text for text, _ in gold))
    predicted = [[(e.start_char, e.end_char) for e in d.ents if e.label_ == LABEL] for d in docs]
    return score_spans(nlp, gold, predicted)


def _to_examples(nlp: Language, data: Iterable[tuple[str, dict[str, Any]]]) -> list[Example]:
    out: list[Example] = []
    for text, ann in data:
        doc: Doc = nlp.make_doc(text)
        try:
            out.append(Example.from_dict(doc, ann))
        except ValueError:
            # Span edges that do not align with tokens cannot be learned.
            logger.debug("Skipping misaligned example: %r", text)
    return out


def train_pipeline(
    data: Sequence[tuple[str, dict[str, Any]]],
    n_iter: int = 20,
    seed: int = 0,
    dropout: float = 0.2,
) -> Language:
    """Train a blank English TECH-only NER pipeline."""
    fix_random_seed(seed)
    nlp = spacy.blank("en")
    ner = nlp.add_pipe("ner")
    ner.add_label(LABEL)  # type: ignore[attr-defined]
    examples = _to_examples(nlp, data)
    if not examples:
        raise ValueError("no usable training examples")
    nlp.initialize(lambda: examples)
    rng = random.Random(seed)
    for _ in range(n_iter):
        rng.shuffle(examples)
        losses: dict[str, float] = {}
        for batch in minibatch(examples, size=16):
            nlp.update(batch, drop=dropout, losses=losses)
    return nlp


def train_ner(
    database_url: str,
    n_iter: int = 20,
    gold_path: Path = GOLD_PATH,
) -> dict[str, Any]:
    """Train from silver data, evaluate on gold, register, and promote if better."""
    gold = load_gold(gold_path)
    catalog = load_catalog(database_url)
    matcher = AliasMatcher(catalog)
    baseline = evaluate_matcher(matcher, gold)

    silver = build_silver(database_url, exclude=[t for t, _ in gold])
    n_pos = sum(1 for _, ann in silver if ann["entities"])
    if n_pos < MIN_TRAIN_POSITIVES:
        return {"status": "skipped", "reason": "insufficient data", "samples": len(silver)}

    nlp = train_pipeline(silver, n_iter=n_iter)
    scores = evaluate_model(nlp, gold)
    metrics: dict[str, Any] = {**scores, "n_train": len(silver)}
    return register_ner(database_url, nlp, metrics, baseline, n_pos=n_pos, n_iter=n_iter)


def register_ner(
    database_url: str,
    nlp: Language,
    metrics: dict[str, Any],
    baseline: dict[str, float],
    n_pos: int = 0,
    n_iter: int = 0,
) -> dict[str, Any]:
    """Save to a temp dir, store in the registry, promote only if it passes the gate."""
    registry = ModelRegistry(database_url)
    active = registry.get_active(MODEL_NAME)
    active_metrics = active.metrics if active else None
    with tempfile.TemporaryDirectory() as tmp:
        nlp.to_disk(tmp)
        artifact = pack_dir(tmp)
    version = registry.save(
        MODEL_NAME,
        artifact,
        ARTIFACT_FORMAT,
        {**metrics, "baseline_f1": baseline["f1"]},
        params={"n_iter": n_iter, "n_positive": n_pos, "spacy": spacy.__version__},
        notes="silver labels from approved aliases; evaluated on tests/fixtures/ner_gold.jsonl",
    )
    promoted = metrics["precision"] >= MIN_PRECISION and should_promote(
        metrics, active_metrics, [baseline], "f1"
    )
    if promoted:
        registry.promote(MODEL_NAME, version)
    logger.info("NER v%d f1=%.3f promoted=%s", version, metrics["f1"], promoted)
    return {
        "status": "promoted" if promoted else "registered",
        "version": version,
        "metrics": metrics,
        "baseline": baseline,
        "promoted": promoted,
    }
