"""Tests for collect_all and per-collector circuit breakers."""

from __future__ import annotations

import logging

import pytest

from src.collectors import BaseCollector
from src.infra.circuit_breaker import CircuitBreaker, State
from src.models import Mention
from src.pipeline.main import collect_all


class _Fake(BaseCollector):
    def __init__(self, name: str, result: list[Mention] | None = None, fail: bool = False) -> None:
        self._name = name
        self._result = result or []
        self._fail = fail
        self.calls = 0

    @property
    def source_name(self) -> str:
        return self._name

    def collect(self) -> list[Mention]:
        self.calls += 1
        if self._fail:
            raise RuntimeError("boom")
        return self._result


def _m(source: str) -> Mention:
    return Mention(source=source, name="Python", url="u", description="d")


def test_failing_collector_does_not_open_other_breaker() -> None:
    # Same source_name on purpose: the old name-keyed breakers collided here.
    bad = _Fake("github", fail=True)
    good = _Fake("github", result=[_m("github")])
    breakers = {bad: CircuitBreaker(), good: CircuitBreaker()}
    for _ in range(3):
        collect_all([bad, good], breakers)
    assert breakers[bad].state == State.OPEN
    assert breakers[good].state == State.CLOSED
    assert good.calls == 3


def test_collect_all_aggregates_and_logs_counts(caplog: pytest.LogCaptureFixture) -> None:
    a = _Fake("a", result=[_m("a"), _m("a")])
    b = _Fake("b", fail=True)
    with caplog.at_level(logging.INFO):
        mentions = collect_all([a, b], {a: CircuitBreaker(), b: CircuitBreaker()})
    assert len(mentions) == 2
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "Collected 2 mentions from a" in text
    assert "Collector b failed" in text
    exc_records = [r for r in caplog.records if "Collector b failed" in r.getMessage()]
    assert exc_records[0].exc_info is not None


def test_open_circuit_is_reported_as_skipped(caplog: pytest.LogCaptureFixture) -> None:
    c = _Fake("c", fail=True)
    breaker = CircuitBreaker(failure_threshold=1)
    collect_all([c], {c: breaker})
    with caplog.at_level(logging.ERROR):
        collect_all([c], {c: breaker})
    assert c.calls == 1
    assert any("skipped (circuit open)" in r.getMessage() for r in caplog.records)
