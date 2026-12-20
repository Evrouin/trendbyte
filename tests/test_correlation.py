"""Tests for correlation detection."""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import numpy as np

from src.analysis.correlation import compute_correlations


def test_find_correlations_empty() -> None:
    conn = MagicMock()
    conn.execute.return_value.fetchall.return_value = []

    @contextmanager
    def fake_connection() -> Iterator[MagicMock]:
        yield conn

    with patch("src.analysis.correlation.sync_connection", fake_connection):
        from src.analysis.correlation import find_correlations

        assert find_correlations() == []


def test_compute_skips_constant_and_sparse_columns() -> None:
    m = np.array([[1, 2, 3, 0], [2, 4, 3, 0], [3, 6, 3, 0], [4, 8, 3, 5], [5, 10, 3, 6]], float)
    out = compute_correlations(m, ["a", "b", "flat", "rare"], 0.5, 4)
    assert out == [{"tech_a": "a", "tech_b": "b", "correlation": 1.0, "co_occurrences": 5}]


def test_compute_synthetic_300_techs_is_fast() -> None:
    rng = np.random.default_rng(0)
    matrix = rng.integers(0, 6, size=(52, 300)).astype(float)
    techs = [f"t{i}" for i in range(300)]
    start = time.perf_counter()
    compute_correlations(matrix, techs, 0.5, 4)
    assert time.perf_counter() - start < 1.0  # was ~1.1s with the per-pair loop; now ~2ms


def test_correlation_logic() -> None:
    """Test that perfectly correlated series are detected."""
    # Simulate the matrix computation directly
    weeks = 6
    matrix = np.zeros((weeks, 2))
    matrix[:, 0] = [1, 2, 3, 4, 5, 6]
    matrix[:, 1] = [2, 4, 6, 8, 10, 12]  # perfectly correlated

    corr = float(np.corrcoef(matrix[:, 0], matrix[:, 1])[0, 1])
    assert corr > 0.99


def test_no_correlation() -> None:
    """Test that uncorrelated series are not matched."""
    weeks = 6
    matrix = np.zeros((weeks, 2))
    matrix[:, 0] = [1, 0, 1, 0, 1, 0]
    matrix[:, 1] = [0, 1, 0, 1, 0, 1]  # anti-correlated

    corr = float(np.corrcoef(matrix[:, 0], matrix[:, 1])[0, 1])
    assert corr < 0.5
