"""
Per-domain circuit breaker.

In-memory only (single instance per spec). Sliding window of failures,
state machine: CLOSED -> OPEN -> HALF_OPEN -> CLOSED/OPEN.

Thread/coro-safe enough for our use: all mutations happen on the asyncio
event loop thread; no external concurrency. We still hold a small lock
for state writes to make the read path obvious.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Deque
from urllib.parse import urlparse


class _State(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class _DomainState:
    state: _State = _State.CLOSED
    failures: Deque[float] = field(default_factory=deque)  # timestamps
    opened_at: float = 0.0
    half_open_in_flight: bool = False


def _domain_of(url: str) -> str:
    try:
        return urlparse(url).netloc.lower() or "_unknown"
    except Exception:
        return "_unknown"


class CircuitBreaker:
    """
    failure_threshold : how many failures inside `window_seconds` open the breaker
    window_seconds    : sliding window
    reset_timeout     : after this many seconds in OPEN, allow a single probe
    """

    def __init__(
        self,
        failure_threshold: int = 5,
        window_seconds: int = 60,
        reset_timeout: int = 300,
    ):
        self.failure_threshold = failure_threshold
        self.window_seconds = window_seconds
        self.reset_timeout = reset_timeout
        self._domains: dict[str, _DomainState] = {}
        self._lock = threading.Lock()

    # ---------- public API ----------

    def can_request(self, url: str) -> bool:
        domain = _domain_of(url)
        now = time.time()
        with self._lock:
            st = self._domains.setdefault(domain, _DomainState())
            self._gc(st, now)

            if st.state is _State.CLOSED:
                return True

            if st.state is _State.OPEN:
                if (now - st.opened_at) >= self.reset_timeout:
                    # transition to HALF_OPEN, allow ONE probe
                    st.state = _State.HALF_OPEN
                    st.half_open_in_flight = True
                    return True
                return False

            # HALF_OPEN
            if st.half_open_in_flight:
                return False
            st.half_open_in_flight = True
            return True

    def record_success(self, url: str) -> None:
        domain = _domain_of(url)
        with self._lock:
            st = self._domains.setdefault(domain, _DomainState())
            if st.state is _State.HALF_OPEN:
                st.state = _State.CLOSED
                st.failures.clear()
                st.opened_at = 0.0
                st.half_open_in_flight = False
            else:
                # decay one failure on a clean success
                if st.failures:
                    st.failures.popleft()
                st.half_open_in_flight = False

    def record_failure(self, url: str) -> None:
        domain = _domain_of(url)
        now = time.time()
        with self._lock:
            st = self._domains.setdefault(domain, _DomainState())
            self._gc(st, now)

            if st.state is _State.HALF_OPEN:
                st.state = _State.OPEN
                st.opened_at = now
                st.half_open_in_flight = False
                return

            st.failures.append(now)
            if len(st.failures) >= self.failure_threshold:
                st.state = _State.OPEN
                st.opened_at = now

    def status(self) -> dict:
        now = time.time()
        with self._lock:
            return {
                domain: {
                    "state": st.state.value,
                    "failures_in_window": len(st.failures),
                    "open_for_seconds": int(now - st.opened_at) if st.opened_at else 0,
                }
                for domain, st in self._domains.items()
            }

    # ---------- internal ----------

    def _gc(self, st: _DomainState, now: float) -> None:
        cutoff = now - self.window_seconds
        while st.failures and st.failures[0] < cutoff:
            st.failures.popleft()
