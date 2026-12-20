"""Training exits non-zero on sub-model failure."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from src.analysis import train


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
