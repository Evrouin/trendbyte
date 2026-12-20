"""Compatibility shim: NER training now lives in ``src.ml.ner_model``."""

from __future__ import annotations

from typing import Any

from src.ml.ner_model import train_ner


class NERTrainer:
    """Thin wrapper kept so ``NERTrainer(database_url).train()`` keeps working."""

    def __init__(self, database_url: str) -> None:
        self._db_url = database_url

    def train(self, n_iter: int = 20) -> dict[str, Any]:
        return train_ner(self._db_url, n_iter=n_iter)
