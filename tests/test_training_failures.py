"""Training exits non-zero on sub-model failure; NER casts floats and keeps better models."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from src.analysis import ner_trainer, train
from src.analysis.ner_trainer import NERTrainer


def test_train_exits_nonzero_after_trying_all_steps() -> None:
    ner = MagicMock()
    ner.return_value.train.return_value = {"status": "complete"}
    with (
        patch.object(train.Config, "from_env", return_value=MagicMock(database_url="x")),
        patch.object(train.TrainingPipeline, "run", return_value={"status": "skipped"}),
        patch("src.analysis.classifier.train", side_effect=RuntimeError("boom")),
        patch("src.analysis.ner_trainer.NERTrainer", ner),
        pytest.raises(SystemExit) as exc,
    ):
        train.train()
    assert exc.value.code == 1
    ner.return_value.train.assert_called_once()


def test_train_ok_does_not_exit() -> None:
    with (
        patch.object(train.Config, "from_env", return_value=MagicMock(database_url="x")),
        patch.object(train.TrainingPipeline, "run", return_value={"status": "skipped"}),
        patch("src.analysis.classifier.train"),
        patch("src.analysis.ner_trainer.NERTrainer") as ner,
    ):
        ner.return_value.train.return_value = {"status": "skipped"}
        train.train()


def test_evaluate_returns_python_float() -> None:
    nlp = MagicMock()
    nlp.return_value.ents = []
    score = NERTrainer("x").evaluate(nlp, [("Rust is fast", {"entities": [(0, 4, "TECH")]})])
    assert isinstance(score, float) and not isinstance(score, np.floating)
    json.dumps({"a": score})


def _fake_nlp() -> Any:
    nlp = MagicMock()
    nlp.to_disk.side_effect = lambda p: (Path(p) / "marker").write_text("new")
    return nlp


def _run_train(tmp_path: Path, new: float, old: float | None, monkeypatch: Any) -> dict[str, Any]:
    model_dir = tmp_path / "models" / "ner_model"
    monkeypatch.setattr(ner_trainer, "MODEL_DIR", model_dir)
    if old is not None:
        model_dir.mkdir(parents=True)
        (model_dir / "marker").write_text("old")
    scores = iter([np.float32(new)] + ([np.float32(old)] if old is not None else []))
    trainer = NERTrainer("x")
    data = [(f"text number {i} Rust", {"entities": [(15, 19, "TECH")]}) for i in range(60)]
    with (
        patch.object(trainer, "generate_training_data", return_value=data),
        patch.object(trainer, "evaluate", side_effect=lambda *_: next(scores)),
        patch.object(ner_trainer.spacy, "load", return_value=_fake_nlp()),
        patch.object(ner_trainer, "Example", MagicMock()),
    ):
        return trainer.train(n_iter=1)


def test_ner_result_json_serializable(tmp_path: Path, monkeypatch: Any) -> None:
    result = _run_train(tmp_path, 0.5, None, monkeypatch)
    json.dumps(result)
    assert result["saved"] is True


def test_ner_worse_score_keeps_existing(tmp_path: Path, monkeypatch: Any) -> None:
    result = _run_train(tmp_path, 0.4, 0.6, monkeypatch)
    assert result["saved"] is False
    assert (tmp_path / "models/ner_model/marker").read_text() == "old"


def test_ner_equal_or_better_replaces(tmp_path: Path, monkeypatch: Any) -> None:
    result = _run_train(tmp_path, 0.6, 0.6, monkeypatch)
    assert result["saved"] is True
    assert (tmp_path / "models/ner_model/marker").read_text() == "new"
    assert [p.name for p in (tmp_path / "models").iterdir()] == ["ner_model"]
