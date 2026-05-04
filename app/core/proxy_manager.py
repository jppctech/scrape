"""
Proxy manager.

Sources (in priority order):
  1. PROXIES env var (comma-separated full URLs)
  2. proxies.txt file at repo root (one per line)
  3. WEBSHARE_API_TOKEN env (fetched once at startup, fails open if unreachable)

Proxies are sticky per BrowserContext (Chromium can only set proxy at
launch). `get_next()` is round-robin and skips proxies whose recent
failure rate exceeds 50%.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Deque, Optional

from app.core.logger import logger


def _normalize(line: str) -> Optional[str]:
    s = line.strip()
    if not s or s.startswith("#"):
        return None
    # Webshare often gives "host:port:user:pass" — convert to URL form
    if "://" not in s and s.count(":") == 3:
        host, port, user, pwd = s.split(":")
        return f"http://{user}:{pwd}@{host}:{port}"
    if "://" not in s and s.count(":") == 1:
        return f"http://{s}"
    return s


def _load_from_env() -> list[str]:
    raw = os.getenv("PROXIES", "").strip()
    if not raw:
        return []
    out: list[str] = []
    for chunk in raw.split(","):
        n = _normalize(chunk)
        if n:
            out.append(n)
    return out


def _load_from_file() -> list[str]:
    # repo root = parent of `app/`
    repo_root = Path(__file__).resolve().parents[2]
    f = repo_root / "proxies.txt"
    if not f.exists():
        return []
    try:
        out: list[str] = []
        for line in f.read_text(encoding="utf-8").splitlines():
            n = _normalize(line)
            if n:
                out.append(n)
        return out
    except Exception as e:
        logger.warning(f"proxies.txt read failed: {e}")
        return []


def _load_from_webshare() -> list[str]:
    token = os.getenv("WEBSHARE_API_TOKEN", "").strip()
    if not token:
        return []
    url = "https://proxy.webshare.io/api/v2/proxy/list/?mode=direct&page=1&page_size=100"
    req = urllib.request.Request(url, headers={"Authorization": f"Token {token}"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode())
        out: list[str] = []
        for p in data.get("results", []):
            user = p.get("username")
            pwd = p.get("password")
            host = p.get("proxy_address")
            port = p.get("port")
            if all([user, pwd, host, port]):
                out.append(f"http://{user}:{pwd}@{host}:{port}")
        logger.info(f"Webshare loaded {len(out)} proxies")
        return out
    except Exception as e:
        logger.warning(f"Webshare fetch failed (non-fatal): {e}")
        return []


@dataclass
class _ProxyHealth:
    successes: int = 0
    failures: int = 0
    recent: Deque[bool] = field(default_factory=lambda: deque(maxlen=20))
    last_used: float = 0.0

    def fail_rate(self) -> float:
        if not self.recent:
            return 0.0
        bad = sum(1 for x in self.recent if not x)
        return bad / len(self.recent)


class ProxyManager:
    def __init__(self):
        self._proxies: list[str] = []
        self._health: dict[str, _ProxyHealth] = {}
        self._idx: int = 0
        self._lock = threading.Lock()
        self._reload()

    # ---------- loading ----------

    def _reload(self) -> None:
        sources = _load_from_env() or _load_from_file() or _load_from_webshare()
        with self._lock:
            self._proxies = sources
            for p in self._proxies:
                self._health.setdefault(p, _ProxyHealth())
            self._idx = 0
        if not self._proxies:
            logger.info("ProxyManager: no proxies configured (running without proxy)")
        else:
            logger.info(f"ProxyManager: {len(self._proxies)} proxies loaded")

    # ---------- public API ----------

    def get_next(self) -> Optional[str]:
        with self._lock:
            n = len(self._proxies)
            if n == 0:
                return None
            # try up to n proxies; pick the first whose recent fail-rate is acceptable
            for _ in range(n):
                proxy = self._proxies[self._idx % n]
                self._idx = (self._idx + 1) % n
                h = self._health.setdefault(proxy, _ProxyHealth())
                if h.fail_rate() <= 0.5:
                    h.last_used = time.time()
                    return proxy
            # everyone is unhealthy — fall back to round-robin anyway
            proxy = self._proxies[self._idx % n]
            self._idx = (self._idx + 1) % n
            return proxy

    def report(self, proxy: Optional[str], ok: bool) -> None:
        if not proxy:
            return
        with self._lock:
            h = self._health.setdefault(proxy, _ProxyHealth())
            h.recent.append(ok)
            if ok:
                h.successes += 1
            else:
                h.failures += 1

    def stats(self) -> dict:
        with self._lock:
            return {
                "total": len(self._proxies),
                "details": [
                    {
                        "proxy": _redact(p),
                        "ok": self._health[p].successes,
                        "fail": self._health[p].failures,
                        "recent_fail_rate": round(self._health[p].fail_rate(), 2),
                    }
                    for p in self._proxies
                ],
            }


def _redact(url: str) -> str:
    """Hide credentials in stats output."""
    try:
        if "@" in url:
            scheme_creds, host = url.split("@", 1)
            scheme = scheme_creds.split("://", 1)[0]
            return f"{scheme}://***@{host}"
    except Exception:
        pass
    return url
