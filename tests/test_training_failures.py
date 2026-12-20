"""Training runs every step and exits non-zero on any failure."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from src.analysis import train


def test_run_steps_continues_after_failure() -> None:
    calls: list[str] = []

    def ok(name: str) -> object:
        def fn(url: str) -> dict[str, str]:
            calls.append(name)
            return {"status": "ok", "url": url}

        return fn

    def boom(url: str) -> None:
        calls.append("boom")
        raise RuntimeError("bad data")

    results, errors = train.run_steps("db", [("a", ok("a")), ("b", boom), ("c", ok("c"))])
    assert calls == ["a", "boom", "c"]
    assert set(results) == {"a", "c"}
    assert errors == ["b: bad data"]


def test_steps_order_labels_before_training() -> None:
    names = [n for n, _ in train._steps()]
    assert names[0] == "label_predictions"
    assert names.index("category") < names.index("category_suggestions")
    assert {"trend", "ner", "is_tech"} <= set(names)
    assert "score_candidates" not in names, "candidate statuses change only through review"


def test_train_exits_nonzero_on_failure() -> None:
    steps = [("x", MagicMock(side_effect=RuntimeError("boom"))), ("y", MagicMock(return_value={}))]
    with (
        patch.object(train.Config, "from_env", return_value=MagicMock(database_url="x")),
        patch.object(train, "_steps", return_value=steps),
        pytest.raises(SystemExit) as exc,
    ):
        train.train()
    assert exc.value.code == 1
    steps[1][1].assert_called_once_with("x")


def test_train_ok_does_not_exit() -> None:
    steps = [("x", MagicMock(return_value={"status": "ok"}))]
    with (
        patch.object(train.Config, "from_env", return_value=MagicMock(database_url="x")),
        patch.object(train, "_steps", return_value=steps),
    ):
        train.train()
