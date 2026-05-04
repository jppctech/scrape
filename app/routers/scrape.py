"""
Routes:
  POST /api/v1/scrape           single URL (sync)
  POST /api/v1/scrape/stream    list of URLs, SSE stream (production endpoint)
  POST /api/v1/scrape/batch     deprecated; kept for backward compatibility
  GET  /api/v1/pool/stats       pool + proxy + circuit-breaker introspection

Design notes:
  - The SSE endpoint enforces a hard 12s session ceiling and emits each
    completed result as it lands, so fast URLs aren't blocked by slow ones.
  - Each per-URL call is wrapped with asyncio.wait_for(timeout_ms/1000) so
    a frozen Chrome tab can't blow past the session ceiling.
  - release_page() is wrapped with asyncio.shield to survive task cancellation
    (the audit's "semaphore leak" bug).
  - Single retry on transient failures only, gated by remaining session budget.
"""
from __future__ import annotations

import asyncio
import time
from typing import AsyncIterator

from fastapi import APIRouter, Depends, Request
from sse_starlette.sse import EventSourceResponse

from app.core.browser_pool import BrowserPool
from app.core.circuit_breaker import CircuitBreaker
from app.models.schemas import (
    BatchScrapeRequest,
    BatchScrapeResponse,
    ScrapeResult,
    ScrapeStreamEvent,
    ScrapeTarget,
)
from app.services.scrape_engine import scrape_page


router = APIRouter(tags=["Scraper"])


# ---------- DI ----------

def get_pool(request: Request) -> BrowserPool:
    return request.app.state.pool


def get_cb(request: Request) -> CircuitBreaker:
    return request.app.state.circuit_breaker


# ---------- core attempt with shielded release ----------

async def _attempt_once(
    target: ScrapeTarget,
    pool: BrowserPool,
    deadline_s: float,
) -> ScrapeResult:
    """One scrape attempt. Wraps release_page with asyncio.shield."""
    remaining = max(0.5, deadline_s - time.time())
    per_url_s = min(target.timeout_ms / 1000, remaining)

    page, slot, entry = await pool.acquire_page()
    error = False
    proxy_ok: bool | None = None
    try:
        result = await asyncio.wait_for(scrape_page(page, target), timeout=per_url_s)
        proxy_ok = result.success and not result.blocked
        if result.blocked or not result.success:
            error = result.blocked  # only mark slot unhealthy on a real block
        return result
    except asyncio.TimeoutError:
        error = True
        proxy_ok = False
        return ScrapeResult(
            url=target.url,
            success=False,
            error=f"timeout after {int(per_url_s * 1000)}ms",
            duration_ms=int(per_url_s * 1000),
        )
    except Exception as e:
        error = True
        proxy_ok = False
        return ScrapeResult(url=target.url, success=False, error=str(e), duration_ms=0)
    finally:
        # Shield the release: a CancelledError from session timeout MUST NOT
        # interrupt the semaphore release path or the pool will drain.
        try:
            await asyncio.shield(
                pool.release_page(slot, entry, error=error, proxy_ok=proxy_ok)
            )
        except asyncio.CancelledError:
            # Re-raise so the calling task ends, but release has already run.
            raise


async def _run_with_retry(
    target: ScrapeTarget,
    pool: BrowserPool,
    cb: CircuitBreaker,
    deadline_s: float,
) -> ScrapeResult:
    """Circuit-break check, run, optional single retry on transient failure."""
    if not cb.can_request(target.url):
        return ScrapeResult(
            url=target.url,
            success=False,
            blocked=True,
            error="circuit_breaker_open",
            duration_ms=0,
        )

    result = await _attempt_once(target, pool, deadline_s)
    result.attempts = 1

    # Decide whether to retry: only if we have budget AND the failure is transient.
    is_transient = (not result.success) and (not result.blocked)
    have_budget = (deadline_s - time.time()) > 5.0  # need at least 5s to retry safely

    if is_transient and target.retry_on_transient and have_budget:
        retry = await _attempt_once(target, pool, deadline_s)
        retry.attempts = 2
        result = retry

    if result.blocked or not result.success:
        cb.record_failure(target.url)
    else:
        cb.record_success(target.url)
    return result


# ---------- single-URL endpoint ----------

@router.post("/scrape", response_model=ScrapeResult)
async def scrape_single(
    target: ScrapeTarget,
    pool: BrowserPool = Depends(get_pool),
    cb: CircuitBreaker = Depends(get_cb),
):
    deadline = time.time() + 12.0
    return await _run_with_retry(target, pool, cb, deadline)


# ---------- SSE streaming endpoint (primary) ----------

def _sse_payload(event: ScrapeStreamEvent) -> dict:
    # sse-starlette: dict with "event"/"data" keys -> SSE frame
    return {"event": event.type, "data": event.model_dump_json(exclude_none=True)}


async def _stream_generator(
    req: BatchScrapeRequest,
    pool: BrowserPool,
    cb: CircuitBreaker,
) -> AsyncIterator[dict]:
    start = time.time()
    deadline = start + (req.global_timeout_ms / 1000)

    # Run all targets in parallel; emit each result as it completes.
    tasks: list[asyncio.Task[ScrapeResult]] = [
        asyncio.create_task(_run_with_retry(t, pool, cb, deadline))
        for t in req.targets
    ]
    task_to_index = {tasks[i]: i for i in range(len(tasks))}

    succeeded = 0
    failed = 0
    blocked = 0

    pending = set(tasks)
    try:
        while pending:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            done, pending = await asyncio.wait(
                pending,
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                # timed out for this iteration -> fall through to cancel branch
                break
            for task in done:
                idx = task_to_index.get(task, -1)
                try:
                    result = task.result()
                except Exception as e:  # extremely unlikely — _run_with_retry catches
                    result = ScrapeResult(
                        url=req.targets[idx].url if idx >= 0 else "",
                        success=False,
                        error=f"unhandled: {e}",
                        duration_ms=0,
                    )
                if result.blocked:
                    blocked += 1
                    failed += 1
                elif result.success:
                    succeeded += 1
                else:
                    failed += 1

                yield _sse_payload(
                    ScrapeStreamEvent(type="result", index=idx, result=result)
                )
    finally:
        leftover = list(pending)
        for task in leftover:
            task.cancel()
        # Drain cancellations briefly so the pool's shielded release_page runs.
        if leftover:
            await asyncio.gather(*leftover, return_exceptions=True)

        for task in leftover:
            idx = task_to_index.get(task, -1)
            if idx < 0:
                continue
            target = req.targets[idx]
            real_result: ScrapeResult | None = None
            if task.done() and not task.cancelled():
                exc = task.exception()
                if exc is None:
                    try:
                        real_result = task.result()
                    except Exception:
                        real_result = None

            if real_result is not None:
                if real_result.blocked:
                    blocked += 1
                    failed += 1
                elif real_result.success:
                    succeeded += 1
                else:
                    failed += 1
                yield _sse_payload(
                    ScrapeStreamEvent(type="result", index=idx, result=real_result)
                )
            else:
                synthetic = ScrapeResult(
                    url=target.url,
                    success=False,
                    error="session_timeout",
                    duration_ms=req.global_timeout_ms,
                )
                failed += 1
                yield _sse_payload(
                    ScrapeStreamEvent(type="result", index=idx, result=synthetic)
                )

        yield _sse_payload(
            ScrapeStreamEvent(
                type="done",
                succeeded=succeeded,
                failed=failed,
                blocked=blocked,
                duration_ms=int((time.time() - start) * 1000),
            )
        )


@router.post("/scrape/stream")
async def scrape_stream(
    req: BatchScrapeRequest,
    pool: BrowserPool = Depends(get_pool),
    cb: CircuitBreaker = Depends(get_cb),
):
    """
    SSE stream of `ScrapeStreamEvent` frames. Frame types:
      result : one URL finished. `result` field carries the ScrapeResult.
      done   : final summary (succeeded/failed/blocked/duration_ms).
    """
    return EventSourceResponse(_stream_generator(req, pool, cb))


# ---------- deprecated batch endpoint (kept for compatibility) ----------

@router.post(
    "/scrape/batch",
    response_model=BatchScrapeResponse,
    deprecated=True,
)
async def scrape_batch(
    req: BatchScrapeRequest,
    pool: BrowserPool = Depends(get_pool),
    cb: CircuitBreaker = Depends(get_cb),
):
    """
    Non-streaming variant. Kept for callers that can't consume SSE.
    Prefer /scrape/stream for production.
    """
    start = time.time()
    deadline = start + (req.global_timeout_ms / 1000)

    if req.parallel:
        tasks = [
            asyncio.create_task(_run_with_retry(t, pool, cb, deadline))
            for t in req.targets
        ]
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=False),
                timeout=req.global_timeout_ms / 1000,
            )
        except asyncio.TimeoutError:
            results = []
            for task, target in zip(tasks, req.targets):
                if task.done() and not task.exception():
                    results.append(task.result())
                else:
                    task.cancel()
                    results.append(
                        ScrapeResult(
                            url=target.url,
                            success=False,
                            error="session_timeout",
                            duration_ms=req.global_timeout_ms,
                        )
                    )
            # let cancellations finish so shielded release runs
            await asyncio.gather(*tasks, return_exceptions=True)
    else:
        results = [await _run_with_retry(t, pool, cb, deadline) for t in req.targets]

    ok = sum(1 for r in results if r.success)
    return BatchScrapeResponse(
        total=len(results),
        succeeded=ok,
        failed=len(results) - ok,
        blocked=sum(1 for r in results if r.blocked),
        duration_ms=int((time.time() - start) * 1000),
        results=results,
    )


# ---------- pool stats ----------

@router.get("/pool/stats")
async def pool_stats(
    pool: BrowserPool = Depends(get_pool),
    cb: CircuitBreaker = Depends(get_cb),
):
    return {
        "pool": pool.stats(),
        "proxy": pool._proxy_manager.stats(),
        "circuit_breaker": cb.status(),
    }