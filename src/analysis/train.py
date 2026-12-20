"""Weekly training job: label past predictions, then train and register every model.

Candidate tech names are scored by `train_is_tech` but never auto-approved or
auto-rejected here; review them with `python -m src.ml.review list`.

Each step runs even if an earlier one fails. Any failure makes the process exit
non-zero so the scheduled job shows red. Models are stored in `model_registry`
and promoted only when they beat the active version and the baselines.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import Any

from src.infra.config import Config
from src.infra.logger import Logger

Logger.setup()
logger = Logger.get(__name__)

Step = tuple[str, Callable[[str], Any]]


def _steps() -> list[Step]:
    from src.ml.category_model import suggest_categories, train_category
    from src.ml.is_tech import train_is_tech
    from src.ml.ner_model import train_ner
    from src.ml.trend_model import label_predictions, train_trend

    return [
        ("label_predictions", label_predictions),
        ("trend", train_trend),
        ("category", train_category),
        ("category_suggestions", suggest_categories),
        ("ner", train_ner),
        ("is_tech", train_is_tech),
    ]


def run_steps(database_url: str, steps: list[Step]) -> tuple[dict[str, Any], list[str]]:
    """Run every step, collecting results and errors. Never stops early."""
    results: dict[str, Any] = {}
    errors: list[str] = []
    for name, fn in steps:
        try:
            results[name] = fn(database_url)
            logger.info("%s: %s", name, json.dumps(results[name], default=str))
        except Exception as e:
            logger.exception("%s failed", name)
            errors.append(f"{name}: {e}")
    return results, errors


def train() -> None:
    """Entry point. Exits 1 if any step failed."""
    config = Config.from_env()
    _, errors = run_steps(config.database_url, _steps())
    if errors:
        logger.error("Training failed: %s", "; ".join(errors))
        sys.exit(1)


if __name__ == "__main__":
    train()
