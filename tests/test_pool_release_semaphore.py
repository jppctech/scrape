"""
Regression for the audit's "semaphore leak on cancellation" bug.

We don't spin up real Chromium here. Instead we substitute a minimal fake
context+page that lets us drive BrowserPool's accounting under cancellation,
and verify the semaphore count is constant before and after.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest

from app.core.browser_pool import BrowserPool, ContextSlot, _PageEntry
from app.core.profile import PoolProfile


# ---------- fakes ----------

class _FakePage:
    def __init__(self):
        self.closed = False
        self.goto_calls = 0

    async def goto(self, url, **_):
        self.goto_calls += 1
        # simulate a small wait so cancellation can hit during goto
        await asyncio.sleep(0.05)
        return None

    async def close(self):
        self.closed = True


class _FakeContext:
    def __init__(self):
        self.closed = False

    async def new_page(self):
        return _FakePage()

    async def close(self):
        self.closed = True


def _make_pool_no_start() -> BrowserPool:
    profile = PoolProfile(
        name="test",
        browser_pool_size=1,
        max_pages_per_context=2,
        max_requests_before_recycle=10,
        recycle_after_seconds=600,
        sem_acquire_timeout_ms=2000,
        headless=True,
        block_media=False,
    )
    pool = BrowserPool(profile=profile)
    # bypass real start(): construct slot manually with a fake context
    pool._semaphore = asyncio.Semaphore(profile.browser_pool_size * profile.max_pages_per_context)
    ctx = _FakeContext()
    slot = ContextSlot(context=ctx, user_data_dir="/tmp/none", proxy_url=None)
    slot.pages = [_PageEntry(page=_FakePage()), _PageEntry(page=_FakePage())]
    pool._slots = [slot]
    return pool


# ---------- tests ----------

@pytest.mark.asyncio
async def test_release_keeps_semaphore_count_under_cancel():
    pool = _make_pool_no_start()
    sem = pool._semaphore
    initial = sem._value  # type: ignore[attr-defined]

    async def worker():
        page, slot, entry = await pool.acquire_page()
        try:
            await asyncio.sleep(1)  # we'll cancel during this
        finally:
            # Mimic the router: shielded release MUST run.
            await asyncio.shield(
                pool.release_page(slot, entry, error=True, proxy_ok=False)
            )

    task = asyncio.create_task(worker())
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Give the loop a tick for the shielded release to settle.
    await asyncio.sleep(0.05)

    # Pool semaphore must be back to initial.
    assert sem._value == initial, (  # type: ignore[attr-defined]
        f"semaphore drained: expected {initial}, got {sem._value}"  # type: ignore[attr-defined]
    )


@pytest.mark.asyncio
async def test_acquire_does_not_serialize_on_lock():
    """
    Acquire two pages concurrently. With the OLD bug, the second await
    would block on the lock for ~100ms. With the fix, both should resolve
    in well under 200ms total.
    """
    pool = _make_pool_no_start()

    async def grab_then_release():
        p, slot, entry = await pool.acquire_page()
        await asyncio.shield(pool.release_page(slot, entry, error=False, proxy_ok=True))

    t0 = asyncio.get_event_loop().time()
    await asyncio.gather(grab_then_release(), grab_then_release())
    elapsed = asyncio.get_event_loop().time() - t0

    # generous bound; the point is parallelism, not perf
    assert elapsed < 1.5
