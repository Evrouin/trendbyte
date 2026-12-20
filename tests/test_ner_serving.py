"""Serving pipeline: alias ruler always present; model optional."""

from __future__ import annotations

import tempfile
from pathlib import Path

import spacy

from src.categorization import ner
from src.categorization.resolver import TechResolver, set_resolver
from src.ml.registry import pack_dir


def _install(**kwargs) -> None:  # type: ignore[no-untyped-def]
    set_resolver(TechResolver.from_mapping(**kwargs))
    ner.reset_cache()


def test_ruler_catches_approved_aliases_without_model() -> None:
    _install(approved={"rust": "Rust", "postgresql": "PostgreSQL", "vs code": "VS Code"})
    names = ner.extract_tech_names("Moving from RUST tooling to postgresql and VS Code")
    assert names == ["RUST", "postgresql", "VS Code"]
    assert ner.extract_best_tech_name("Why rust?") == "rust"


def test_pipeline_does_not_need_models_dir() -> None:
    _install(approved={"rust": "Rust"})
    nlp = ner._get_nlp()
    assert nlp.pipe_names == ["entity_ruler"]
    assert not hasattr(ner, "_MODEL_PATH")


def test_ambiguous_alias_dropped_without_context() -> None:
    _install(approved={"go": "Go", "rust": "Rust"}, ambiguous=["go"])
    assert ner.extract_tech_names("Go to the market today") == []
    assert ner.extract_tech_names("Rust or Go for the backend") == ["Rust", "Go"]


def test_candidate_and_rejected_aliases_not_extracted() -> None:
    _install(
        approved={"rust": "Rust"},
        candidate={"shell": "Shell"},
        rejected={"house": "House"},
    )
    assert ner.extract_tech_names("The House shell and Rust") == ["Rust"]


def test_empty_text() -> None:
    assert ner.extract_tech_names("") == []
    assert ner.extract_best_tech_name("nothing here") == ""


def test_ruler_picks_up_catalog_changes() -> None:
    _install(approved={"rust": "Rust"})
    assert ner.extract_tech_names("zig and rust") == ["rust"]
    set_resolver(TechResolver.from_mapping({"rust": "Rust", "zig": "Zig"}))
    assert ner.extract_tech_names("zig and rust") == ["zig", "rust"]


def _tiny_model_bytes() -> bytes:
    nlp = spacy.blank("en")
    nlp.add_pipe("ner").add_label("TECH")
    nlp.initialize()
    with tempfile.TemporaryDirectory() as tmp:
        nlp.to_disk(tmp)
        return pack_dir(Path(tmp))


def test_active_model_loaded_with_ruler_first() -> None:
    _install(approved={"rust": "Rust"})
    ner.set_model_source(lambda: (7, _tiny_model_bytes()))
    nlp = ner._get_nlp()
    assert nlp.pipe_names == ["entity_ruler", "ner"]
    assert ner.extract_tech_names("I love rust") == ["rust"]


def test_registry_failure_falls_back_to_ruler() -> None:
    def boom() -> tuple[int, bytes] | None:
        raise RuntimeError("db down")

    _install(approved={"rust": "Rust"})
    ner.set_model_source(boom)
    assert ner.extract_tech_names("rust") == ["rust"]
