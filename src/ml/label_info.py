"""Which label the active trend model was trained on, read from its registry metrics.

Pure Python so the API can use it without importing sklearn.
"""

from __future__ import annotations

import math
from typing import Any

DEFAULT_LABEL = "A"  # models saved before label B existed carry no `metrics.label`


def label_prevalence(metrics: dict[str, Any] | None) -> float | None:
    """Prevalence of the model's own label (`metrics[metrics.label or "A"].prevalence`)."""
    metrics = metrics or {}
    label = metrics.get("label") or DEFAULT_LABEL
    section = metrics.get(label)
    value = section.get("prevalence") if isinstance(section, dict) else None
    if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value):
        return float(value) if 0 < value <= 1 else None
    return None
