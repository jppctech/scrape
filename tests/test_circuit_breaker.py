"""
Circuit breaker behaviour: closed -> open after threshold, half-open probe,
recovery on success, immediate re-open on half-open failure.
"""
from __future__ import annotations

import time

from app.core.circuit_breaker import CircuitBreaker


URL = "https://www.amazon.in/dp/X"


def test_closed_when_no_failures():
    cb = CircuitBreaker(failure_threshold=3, window_seconds=60, reset_timeout=1)
    assert cb.can_request(URL) is True


def test_opens_after_threshold():
    cb = CircuitBreaker(failure_threshold=3, window_seconds=60, reset_timeout=1)
    cb.record_failure(URL)
    cb.record_failure(URL)
    assert cb.can_request(URL) is True
    cb.record_failure(URL)  # third
    assert cb.can_request(URL) is False


def test_half_open_after_reset_then_recover():
    cb = CircuitBreaker(failure_threshold=2, window_seconds=60, reset_timeout=1)
    cb.record_failure(URL)
    cb.record_failure(URL)
    assert cb.can_request(URL) is False  # OPEN

    time.sleep(1.05)  # past reset_timeout
    # First call after reset = half-open probe (allowed)
    assert cb.can_request(URL) is True
    # Concurrent probe is blocked while one is in flight
    assert cb.can_request(URL) is False

    cb.record_success(URL)
    # Now CLOSED again
    assert cb.can_request(URL) is True


def test_half_open_failure_reopens():
    cb = CircuitBreaker(failure_threshold=2, window_seconds=60, reset_timeout=1)
    cb.record_failure(URL)
    cb.record_failure(URL)
    time.sleep(1.05)
    assert cb.can_request(URL) is True   # half-open probe
    cb.record_failure(URL)               # probe failed -> back to OPEN
    assert cb.can_request(URL) is False


def test_status_shape():
    cb = CircuitBreaker()
    cb.record_failure(URL)
    s = cb.status()
    assert "www.amazon.in" in s
    assert s["www.amazon.in"]["failures_in_window"] == 1
