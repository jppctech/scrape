from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator


class WaitStrategy(str, Enum):
    selector = "selector"            # default: domcontentloaded + wait for known selector
    load = "load"
    domcontentloaded = "domcontentloaded"
    timeout = "timeout"


class ScrapeTarget(BaseModel):
    url: str
    wait_strategy: WaitStrategy = WaitStrategy.selector
    wait_selector: Optional[str] = None         # if None, looked up from selectors.json by domain
    wait_ms: int = 0
    scroll: bool = False                        # off by default — saves 2-6s/request
    actions: Optional[list[dict[str, Any]]] = None
    extract_selector: Optional[str] = None
    return_screenshot: bool = False
    timeout_ms: int = 11000                     # per-URL hard cap; clamped to <=11s so SSE 12s ceiling holds
    retry_on_transient: bool = True             # 1 retry on transient (non-block) failure

    @field_validator("wait_ms")
    @classmethod
    def clamp_wait(cls, v: int) -> int:
        return max(0, min(v, 4000))

    @field_validator("timeout_ms")
    @classmethod
    def clamp_timeout(cls, v: int) -> int:
        # Hard floor 4s, hard ceiling 11s — this protects the 12s SSE session ceiling.
        return max(4000, min(v, 11000))


class BatchScrapeRequest(BaseModel):
    targets: list[ScrapeTarget]
    parallel: bool = True
    global_timeout_ms: int = Field(default=12000, ge=4000, le=12000)

    @field_validator("targets")
    @classmethod
    def limit_batch(cls, v: list[ScrapeTarget]) -> list[ScrapeTarget]:
        if not v:
            raise ValueError("targets must contain at least 1 URL")
        if len(v) > 20:
            raise ValueError("Max 20 URLs per session (per spec)")
        return v


class ScrapeResult(BaseModel):
    url: str
    success: bool
    status_code: Optional[int] = None
    html: Optional[str] = None
    text: Optional[str] = None
    title: Optional[str] = None
    screenshot_b64: Optional[str] = None
    extracted: Optional[str] = None
    error: Optional[str] = None
    duration_ms: int = 0
    blocked: bool = False
    attempts: int = 1


class BatchScrapeResponse(BaseModel):
    total: int
    succeeded: int
    failed: int
    blocked: int
    duration_ms: int
    results: list[ScrapeResult]


class ScrapeStreamEvent(BaseModel):
    """Wire format for one SSE `data:` frame on /scrape/stream."""
    type: str                       # "result" | "done" | "error"
    index: Optional[int] = None     # original target index, when type == "result"
    result: Optional[ScrapeResult] = None
    succeeded: Optional[int] = None
    failed: Optional[int] = None
    blocked: Optional[int] = None
    duration_ms: Optional[int] = None