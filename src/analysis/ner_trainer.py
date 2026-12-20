from __future__ import annotations

import random
import shutil
import tempfile
from pathlib import Path
from typing import Any

import psycopg
import spacy
from psycopg.rows import dict_row
from spacy.training import Example

from src.infra.logger import Logger

logger = Logger.get(__name__)

MODEL_DIR = Path(__file__).parent.parent.parent / "models" / "ner_model"


class NERTrainer:
    def __init__(self, database_url: str) -> None:
        self._db_url = database_url

    def generate_training_data(self) -> list[tuple[str, dict[str, Any]]]:
        with psycopg.connect(self._db_url, row_factory=dict_row) as conn:
            rows = conn.execute(
                "SELECT DISTINCT ON (description) name, description "
                "FROM mentions WHERE description != '' AND LENGTH(description) > 10 "
                "LIMIT 2000"
            ).fetchall()

        data: list[tuple[str, dict[str, Any]]] = []
        for row in rows:
            text = row["description"]
            name = row["name"]
            start = text.find(name)
            if start == -1:
                start = text.lower().find(name.lower())
            if start == -1:
                continue
            end = start + len(name)
            data.append((text, {"entities": [(start, end, "TECH")]}))

        return data

    def train(self, n_iter: int = 30) -> dict[str, Any]:
        training_data = self.generate_training_data()
        if len(training_data) < 50:
            return {
                "status": "skipped",
                "reason": "insufficient data",
                "samples": len(training_data),
            }

        random.shuffle(training_data)
        split = int(len(training_data) * 0.8)
        train_data = training_data[:split]
        test_data = training_data[split:]

        nlp = spacy.load("en_core_web_sm")
        if "ner" not in nlp.pipe_names:
            nlp.add_pipe("ner", last=True)
        ner = nlp.get_pipe("ner")
        ner.add_label("TECH")

        other_pipes = [p for p in nlp.pipe_names if p != "ner"]
        with nlp.disable_pipes(*other_pipes):
            optimizer = nlp.resume_training()
            last_loss = 0.0
            for _ in range(n_iter):
                random.shuffle(train_data)
                losses: dict[str, float] = {}
                for text, annot in train_data:
                    try:
                        doc = nlp.make_doc(text)
                        example = Example.from_dict(doc, annot)
                        nlp.update([example], drop=0.3, sgd=optimizer, losses=losses)
                    except Exception:
                        continue
                last_loss = losses.get("ner", 0.0)

        accuracy = float(self.evaluate(nlp, test_data))
        last_loss = float(last_loss)

        saved = self._save_if_better(nlp, test_data, accuracy)

        logger.info(
            "NER training complete",
            extra={
                "samples": len(train_data),
                "loss": round(last_loss, 4),
                "accuracy": round(accuracy, 4),
                "saved": saved,
            },
        )

        return {
            "status": "complete",
            "samples": len(train_data),
            "test_samples": len(test_data),
            "loss": round(last_loss, 4),
            "accuracy": round(accuracy, 4),
            "saved": saved,
        }

    def _save_if_better(
        self, nlp: Any, test_data: list[tuple[str, dict[str, Any]]], new_score: float
    ) -> bool:
        """Replace the stored model only if it scores >= the existing one on test_data."""
        if MODEL_DIR.exists():
            try:
                old_score = float(self.evaluate(spacy.load(str(MODEL_DIR)), test_data))
            except Exception as e:
                logger.warning("Existing NER model unreadable (%s); replacing", e)
                old_score = -1.0
            if new_score < old_score:
                logger.info(
                    "New NER score %.4f < existing %.4f; keeping existing", new_score, old_score
                )
                return False

        MODEL_DIR.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="ner_model_", dir=MODEL_DIR.parent))
        try:
            nlp.to_disk(str(tmp))
            if MODEL_DIR.exists():
                shutil.rmtree(MODEL_DIR)
            tmp.rename(MODEL_DIR)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return True

    def evaluate(self, nlp: Any, test_data: list[tuple[str, dict[str, Any]]]) -> float:
        correct = 0
        total = 0
        for text, annot in test_data:
            doc = nlp(text)
            expected = {text[s:e] for s, e, _ in annot["entities"]}
            predicted = {ent.text for ent in doc.ents if ent.label_ == "TECH"}
            if expected & predicted:
                correct += 1
            total += 1
        return float(correct / total) if total > 0 else 0.0
