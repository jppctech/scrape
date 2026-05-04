"""
Selector loader.

Reads `selectors.json` at the repo root (next to requirements.txt). The
file is editable in production without rebuilding/redeploying — change
the JSON, restart the service.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from app.core.logger import logger


@dataclass(frozen=True)
class DomainSelectors:
    wait: Optional[str]
    extract: Optional[str]


_DEFAULT = DomainSelectors(wait="h1, [itemprop=name], main", extract=None)


class SelectorRegistry:
    def __init__(self, path: Optional[Path] = None):
        self._path = path or (Path(__file__).resolve().parents[2] / "selectors.json")
        self._domains: dict[str, DomainSelectors] = {}
        self._default: DomainSelectors = _DEFAULT
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            logger.warning(f"selectors.json missing at {self._path} — using defaults")
            return
        except Exception as e:
            logger.warning(f"selectors.json parse failed: {e} — using defaults")
            return

        for domain, sel in (data.get("domains") or {}).items():
            self._domains[domain.lower()] = DomainSelectors(
                wait=sel.get("wait"),
                extract=sel.get("extract"),
            )

        d = data.get("default") or {}
        if d:
            self._default = DomainSelectors(
                wait=d.get("wait") or _DEFAULT.wait,
                extract=d.get("extract"),
            )

    def for_url(self, url: str) -> DomainSelectors:
        try:
            host = urlparse(url).netloc.lower()
        except Exception:
            return self._default
        return self._domains.get(host, self._default)


# module-level singleton; hot-reload not needed (restart picks up edits)
registry = SelectorRegistry()
