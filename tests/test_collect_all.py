"""Tests for collect_all and per-collector circuit breakers."""

from __future__ import annotations

import logging
import threading
import time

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


class _Slow(_Fake):
    def __init__(self, name: str, delay: float, result: list[Mention] | None = None) -> None:
        super().__init__(name, result)
        self._delay = delay

    def collect(self) -> list[Mention]:
        time.sleep(self._delay)
        return super().collect()


def test_timed_out_collector_fails_without_blocking_others(
    caplog: pytest.LogCaptureFixture,
) -> None:
    hung = _Slow("hung", 1.5, [_m("hung")])
    ok = _Fake("ok", result=[_m("ok")])
    breakers = {hung: CircuitBreaker(), ok: CircuitBreaker()}
    start = time.monotonic()
    with caplog.at_level(logging.INFO):
        mentions = collect_all([hung, ok], breakers, timeout=0.2)
    assert time.monotonic() - start < 1.0
    assert [m.source for m in mentions] == ["ok"]
    assert breakers[hung].failures == 1
    assert breakers[ok].failures == 0
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "Collector hung timed out after" in text
    assert "Collected 1 mentions from ok in" in text


def test_late_result_is_discarded_and_breaker_unchanged_after() -> None:
    late = _Slow("late", 0.4, [_m("late")])
    breaker = CircuitBreaker()
    assert collect_all([late], {late: breaker}, timeout=0.1) == []
    time.sleep(0.5)  # worker finishes; must not flip the breaker or add mentions
    assert breaker.failures == 1
    assert breaker.state == State.CLOSED


def test_results_are_in_collector_order_and_wall_time_is_slowest() -> None:
    a = _Slow("a", 0.4, [_m("a")])
    b = _Slow("b", 0.1, [_m("b")])
    c = _Slow("c", 0.2, [_m("c")])
    start = time.monotonic()
    mentions = collect_all([a, b, c], {x: CircuitBreaker() for x in (a, b, c)}, timeout=5)
    elapsed = time.monotonic() - start
    assert [m.source for m in mentions] == ["a", "b", "c"]
    assert elapsed < 0.4 + 0.25  # not the 0.7s sum


def test_timeouts_open_breaker_after_threshold() -> None:
    hung = _Slow("hung", 0.3)
    breaker = CircuitBreaker(failure_threshold=2)
    for _ in range(2):
        collect_all([hung], {hung: breaker}, timeout=0.05)
    assert breaker.state == State.OPEN
    time.sleep(0.4)  # both workers finish and count their calls
    calls = hung.calls
    collect_all([hung], {hung: breaker}, timeout=0.05)
    time.sleep(0.4)
    assert hung.calls == calls  # skipped, never submitted


def test_hung_thread_does_not_block_return() -> None:
    release = threading.Event()

    class Hung(_Fake):
        def collect(self) -> list[Mention]:
            release.wait(30)
            return []

    h = Hung("h")
    start = time.monotonic()
    try:
        assert collect_all([h], {h: CircuitBreaker()}, timeout=0.1) == []
        assert time.monotonic() - start < 1.0
    finally:
        release.set()


def test_timeout_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLLECTOR_TIMEOUT_SECONDS", "0.1")
    slow = _Slow("slow", 0.5)
    start = time.monotonic()
    collect_all([slow], {slow: CircuitBreaker()})
    assert time.monotonic() - start < 0.4


def test_invalid_env_timeout_uses_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.pipeline.main import DEFAULT_COLLECTOR_TIMEOUT_SECONDS, _collector_timeout

    monkeypatch.setenv("COLLECTOR_TIMEOUT_SECONDS", "abc")
    assert _collector_timeout() == DEFAULT_COLLECTOR_TIMEOUT_SECONDS
    monkeypatch.delenv("COLLECTOR_TIMEOUT_SECONDS")
    assert _collector_timeout() == DEFAULT_COLLECTOR_TIMEOUT_SECONDS


def test_collector_raising_timeout_error_is_a_plain_failure() -> None:
    class Raises(_Fake):
        def collect(self) -> list[Mention]:
            raise TimeoutError("socket")

    r = Raises("r")
    breaker = CircuitBreaker()
    assert collect_all([r], {r: breaker}, timeout=5) == []
    assert breaker.failures == 1
