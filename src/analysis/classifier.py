"""Category prediction served from the active ``category`` model in the registry."""

from __future__ import annotations

from typing import Any

from src.infra.config import Config
from src.infra.logger import Logger
from src.ml.category_model import MODEL_NAME, make_doc, train_category
from src.ml.registry import ModelRegistry, load_joblib

logger = Logger.get(__name__)

MIN_CONFIDENCE = 0.3
SHORT_TEXT_AS_NAME = 40

_registries: dict[str, ModelRegistry] = {}
_models: dict[tuple[str, int], Any] = {}


def train() -> None:
    """Train the category model from reviewed labels (see ``src.ml.category_model``)."""
    train_category(Config.from_env().database_url)


def _load_model() -> Any | None:
    """Active category model, cached per (database, version). None if there is none."""
    url = Config.from_env().database_url
    registry = _registries.setdefault(url, ModelRegistry(url))
    try:
        version = registry.active_version(MODEL_NAME)
    except Exception as e:
        logger.warning("Category model unavailable: %s", e)
        return None
    if version is None:
        return None
    key = (url, version)
    if key not in _models:
        row = registry.get(MODEL_NAME, version)
        if row is None:
            return None
        _models[key] = load_joblib(row.artifact)
    return _models[key]


def clear_cache() -> None:
    _registries.clear()
    _models.clear()


def _doc(text: str, name: str | None) -> tuple[str, str]:
    """Short free text is most likely a tech name, so it feeds the name features too."""
    if name is None and len(text) <= SHORT_TEXT_AS_NAME:
        name = text
    return make_doc([name or ""], [text])


def predict(description: str, name: str | None = None) -> str:
    """Predict category. Returns 'other' without an active model or below 0.3 confidence."""
    model = _load_model()
    if model is None:
        return "other"
    proba = model.predict_proba([_doc(description, name)])[0]
    best = int(proba.argmax())
    if proba[best] < MIN_CONFIDENCE:
        return "other"
    return str(model.classes_[best])


def predict_proba(description: str, name: str | None = None) -> dict[str, float]:
    """Return confidence per category."""
    model = _load_model()
    if model is None:
        return {"other": 1.0}
    proba = model.predict_proba([_doc(description, name)])[0]
    return {str(c): round(float(p), 4) for c, p in zip(model.classes_, proba, strict=False)}
