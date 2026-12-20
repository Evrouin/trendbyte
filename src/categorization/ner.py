"""Tech name extraction.

Serving pipeline: the active ``ner`` model from the model registry (when there
is one) plus an ``entity_ruler`` over APPROVED catalog aliases. The ruler runs
first and never gets overwritten, so curated names are always caught and the
model only adds names the catalog does not know. With no active model the
pipeline is a blank English tokenizer plus the ruler; nothing is read from
``models/`` on disk.
"""

from __future__ import annotations

import atexit
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import spacy
from spacy.language import Language
from spacy.tokens import Doc, Span

from src.categorization.resolver import get_resolver
from src.infra.logger import Logger
from src.ml.registry import ModelRegistry, unpack_dir

logger = Logger.get(__name__)

LABEL = "TECH"
MODEL_NAME = "ner"
_MODEL_TTL_SECONDS = 300.0

# (version, artifact bytes) of the active model, or None when there is none.
ModelSource = Callable[[], tuple[int, bytes] | None]

_model_source: ModelSource | None = None
_model_dirs: dict[int, Path] = {}
_tempdirs: list[tempfile.TemporaryDirectory[str]] = []
_active: tuple[float, int | None] = (0.0, None)  # (checked_at, version)
_nlp: Language | None = None
_nlp_key: tuple[int | None, int] | None = None


def set_model_source(source: ModelSource | None) -> None:
    """Override where the active model comes from (used by tests)."""
    global _model_source
    _model_source = source
    reset_cache()


def reset_cache() -> None:
    global _nlp, _nlp_key, _active
    _nlp = None
    _nlp_key = None
    _active = (0.0, None)
    _model_dirs.clear()


def _registry_source() -> tuple[int, bytes] | None:
    url = os.environ.get("DATABASE_URL")
    if not url:
        return None
    model = ModelRegistry(url).load_active(MODEL_NAME)
    if model is None:
        return None
    return model.version, model.artifact


def _active_model_dir() -> tuple[int | None, Path | None]:
    """Unpack the active model once per version; re-check the registry every few minutes."""
    global _active
    checked_at, version = _active
    if version is not None and time.monotonic() - checked_at < _MODEL_TTL_SECONDS:
        return version, _model_dirs.get(version)
    source = _model_source or _registry_source
    try:
        found = source()
    except Exception as exc:  # registry unreachable: serve with the ruler only
        logger.warning("Active NER model unavailable, using ruler only: %s", exc)
        found = None
    if found is None:
        _active = (time.monotonic(), None)
        return None, None
    version, artifact = found
    if version not in _model_dirs:
        tmp = tempfile.TemporaryDirectory(prefix="tb_ner_")
        _tempdirs.append(tmp)
        _model_dirs[version] = unpack_dir(artifact, tmp.name)
    _active = (time.monotonic(), version)
    return version, _model_dirs[version]


def _build_pipeline(model_dir: Path | None, aliases: set[str]) -> Language:
    if model_dir is not None:
        nlp = spacy.load(model_dir)
        ruler = nlp.add_pipe(
            "entity_ruler",
            before="ner",
            config={"phrase_matcher_attr": "LOWER", "overwrite_ents": False},
        )
    else:
        nlp = spacy.blank("en")
        ruler = nlp.add_pipe(
            "entity_ruler",
            config={"phrase_matcher_attr": "LOWER", "overwrite_ents": False},
        )
    ruler.add_patterns(  # type: ignore[attr-defined]
        [{"label": LABEL, "pattern": a} for a in sorted(aliases) if len(a) > 1]
    )
    return nlp


def _get_nlp() -> Language:
    global _nlp, _nlp_key
    version, model_dir = _active_model_dir()
    aliases = get_resolver().get_all_aliases()
    key = (version, hash(frozenset(aliases)))
    if _nlp is None or _nlp_key != key:
        _nlp = _build_pipeline(model_dir, aliases)
        _nlp_key = key
    return _nlp


def _has_tech_context(doc: Doc, ent: Span) -> bool:
    resolver = get_resolver()
    window = doc[max(0, ent.start - 10) : min(len(doc), ent.end + 10)]
    for token in window:
        if token.i >= ent.start and token.i < ent.end:
            continue
        if resolver.resolve(token.text) is not None and token.text.lower() != ent.text.lower():
            return True
    return False


def extract_tech_names(text: str) -> list[str]:
    """Extract technology names from text using the model plus approved aliases."""
    if not text:
        return []

    cleaned = text.replace("r/", "subreddit_").replace("R/", "subreddit_")

    doc = _get_nlp()(cleaned)

    resolver = get_resolver()
    names: list[str] = []
    for ent in doc.ents:
        if ent.label_ != LABEL:
            continue
        if ent.text.lower() == "subreddit":
            continue
        if len(ent.text) < 2:
            continue
        if resolver.is_ambiguous(ent.text) and not _has_tech_context(doc, ent):
            continue
        names.append(ent.text)

    seen: set[str] = set()
    unique: list[str] = []
    for name in names:
        lower = name.lower()
        if lower not in seen:
            seen.add(lower)
            unique.append(name)

    return unique


def extract_best_tech_name(text: str) -> str:
    """Extract the single most relevant tech name from text."""
    names = extract_tech_names(text)
    return names[0] if names else ""


def _cleanup_tempdirs() -> None:
    for tmp in _tempdirs:
        tmp.cleanup()


atexit.register(_cleanup_tempdirs)
