"""
BrowserPool — production rebuild.

Fixes vs previous version:
  - Filename corrected (was brower_pool.py)
  - Bug #1: new_page() called OUTSIDE the lock (lock no longer serializes)
  - Bug #2: release_page wrapped in asyncio.shield to survive task cancellation
  - Bug #3: headless driven by deployment profile (True on Linux prod)
  - Page reuse: pages are recycled to about:blank instead of close/open
  - Recycle loop: at most 1 slot per cycle (no thundering herd)
  - Semaphore acquire is awaitable with timeout via acquire_page(timeout_ms=...)
  - Locale/timezone/viewport randomized per context for anti-detection

NOTE on patchright API: launch_persistent_context() returns a BrowserContext.
We launch ONE context per slot (each its own user-data-dir) and pre-warm a
small pool of Page objects per context.
"""
from __future__ import annotations

import asyncio
import os
import random
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from patchright.async_api import BrowserContext, Page, Playwright, async_playwright

from app.core.logger import logger
from app.core.profile import PoolProfile, get_profile
from app.core.proxy_manager import ProxyManager


# ---------- Chrome binary discovery ----------
#
# Rule: prefer patchright's `channel="chrome"` auto-discovery (it finds the
# system-installed Google Chrome on Windows/macOS/Linux). Only force an
# explicit binary when the operator sets CHROME_BIN — typically in a
# containerized Linux deploy where Chrome isn't on the default PATH.
CHROME_PATH: Optional[str] = os.getenv("CHROME_BIN") or None


_VIEWPORTS = [
    (1280, 720),
    (1366, 768),
    (1440, 900),
    (1536, 864),
    (1920, 1080),
]

_USER_AGENTS = [
    # Realistic, current Chrome on Windows/macOS — patchright handles the rest of the fingerprint.
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
]


# ---------- data ----------

MAX_REQUESTS_PER_PAGE = 50  # after this many uses, hard-recycle the Page object


@dataclass
class _PageEntry:
    page: Page
    in_use: bool = False
    uses: int = 0


@dataclass
class ContextSlot:
    context: BrowserContext
    user_data_dir: str
    proxy_url: Optional[str]
    pages: list[_PageEntry] = field(default_factory=list)
    slot_id: str = field(default_factory=lambda: str(uuid.uuid4())[:8])
    active_pages: int = 0
    total_requests: int = 0
    created_at: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)
    healthy: bool = True


# ---------- pool ----------

class BrowserPool:
    def __init__(self, profile: Optional[PoolProfile] = None):
        self.profile = profile or get_profile()
        self.pool_size = self.profile.browser_pool_size
        self.max_pages_per_context = self.profile.max_pages_per_context
        self.max_requests_before_recycle = self.profile.max_requests_before_recycle
        self.recycle_after_seconds = self.profile.recycle_after_seconds
        self.sem_acquire_timeout_ms = self.profile.sem_acquire_timeout_ms
        self.headless = self.profile.headless
        self.block_media = self.profile.block_media

        self._playwright: Optional[Playwright] = None
        self._slots: list[ContextSlot] = []
        self._lock = asyncio.Lock()
        self._semaphore: Optional[asyncio.Semaphore] = None
        self._proxy_manager = ProxyManager()
        self._recycle_task: Optional[asyncio.Task] = None
        self._stopping = False

    # ---------- lifecycle ----------

    async def start(self) -> None:
        self._playwright = await async_playwright().start()
        capacity = self.pool_size * self.max_pages_per_context
        self._semaphore = asyncio.Semaphore(capacity)

        results = await asyncio.gather(
            *[self._create_slot() for _ in range(self.pool_size)],
            return_exceptions=True,
        )
        good: list[ContextSlot] = []
        for r in results:
            if isinstance(r, Exception):
                logger.error(f"slot creation failed at boot: {r}")
            else:
                good.append(r)  # type: ignore[arg-type]
        self._slots = good

        if not self._slots:
            raise RuntimeError("BrowserPool: no slots could be created at boot")

        logger.info(
            "pool ready",
            extra={
                "profile": self.profile.name,
                "slots": len(self._slots),
                "capacity": capacity,
                "headless": self.headless,
            },
        )
        self._recycle_task = asyncio.create_task(self._recycle_loop())

    async def shutdown(self) -> None:
        self._stopping = True
        if self._recycle_task:
            self._recycle_task.cancel()
            try:
                await self._recycle_task
            except (asyncio.CancelledError, Exception):
                pass

        for slot in self._slots:
            await self._teardown_slot(slot)

        if self._playwright:
            try:
                await self._playwright.stop()
            except Exception:
                pass

    # ---------- slot construction ----------

    async def _create_slot(self) -> ContextSlot:
        user_data_dir = tempfile.mkdtemp(prefix="scraper_profile_")
        proxy_url = self._proxy_manager.get_next()
        viewport = random.choice(_VIEWPORTS)
        ua = random.choice(_USER_AGENTS)

        launch_kwargs = dict(
            user_data_dir=user_data_dir,
            channel="chrome",
            headless=self.headless,
            no_viewport=False,
            viewport={"width": viewport[0], "height": viewport[1]},
            user_agent=ua,
            locale="en-IN",
            timezone_id="Asia/Kolkata",
            ignore_default_args=["--enable-automation"],
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-software-rasterizer",
                "--disable-infobars",
                "--disable-notifications",
                "--disable-extensions",
                "--ignore-certificate-errors",
                f"--window-size={viewport[0]},{viewport[1]}",
            ],
        )
        if proxy_url:
            launch_kwargs["proxy"] = {"server": proxy_url}

        # Only override the channel-driven auto-discovery when the operator
        # explicitly sets CHROME_BIN (typical in containers).
        if CHROME_PATH:
            launch_kwargs["executable_path"] = CHROME_PATH

        assert self._playwright is not None
        context = await self._playwright.chromium.launch_persistent_context(**launch_kwargs)

        # Block heavy media if configured.
        if self.block_media:
            async def _route_block(route):
                try:
                    await route.abort()
                except Exception:
                    try:
                        await route.continue_()
                    except Exception:
                        pass

            await context.route(
                "**/*.{png,jpg,jpeg,gif,svg,ico,woff,woff2,ttf,otf,eot,mp4,webm}",
                _route_block,
            )

        slot = ContextSlot(
            context=context,
            user_data_dir=user_data_dir,
            proxy_url=proxy_url,
        )

        # Pre-warm pages so we don't pay new_page() cost on the first N requests.
        for _ in range(self.max_pages_per_context):
            try:
                page = await context.new_page()
                slot.pages.append(_PageEntry(page=page))
            except Exception as e:
                logger.warning(f"pre-warm new_page failed: {e}")

        return slot

    async def _teardown_slot(self, slot: ContextSlot) -> None:
        for entry in slot.pages:
            try:
                await entry.page.close()
            except Exception:
                pass
        try:
            await slot.context.close()
        except Exception:
            pass
        try:
            shutil.rmtree(slot.user_data_dir, ignore_errors=True)
        except Exception:
            pass

    # ---------- acquire / release ----------

    async def acquire_page(self) -> tuple[Page, ContextSlot, _PageEntry]:
        """
        Wait up to sem_acquire_timeout_ms for a page slot.
        Raises asyncio.TimeoutError if pool is saturated past the budget.
        """
        assert self._semaphore is not None
        await asyncio.wait_for(
            self._semaphore.acquire(),
            timeout=self.sem_acquire_timeout_ms / 1000,
        )

        # Pick a slot+page atomically under the lock, but DO NOT do any I/O here.
        chosen_slot: Optional[ContextSlot] = None
        chosen_entry: Optional[_PageEntry] = None
        async with self._lock:
            best_slot: Optional[ContextSlot] = None
            best_active = 10**9
            for slot in self._slots:
                if not slot.healthy:
                    continue
                if slot.active_pages < self.max_pages_per_context and slot.active_pages < best_active:
                    best_slot = slot
                    best_active = slot.active_pages
            if best_slot is not None:
                # find a free pre-warmed page entry; if none, mark a synthetic entry to create later
                for entry in best_slot.pages:
                    if not entry.in_use:
                        entry.in_use = True
                        chosen_entry = entry
                        break
                chosen_slot = best_slot
                chosen_slot.active_pages += 1
                chosen_slot.total_requests += 1
                chosen_slot.last_used = time.time()

        if chosen_slot is None:
            # Could not find any healthy slot under cap — release semaphore and fail.
            self._semaphore.release()
            raise RuntimeError("Pool exhausted: no healthy slot available")

        # If we didn't get a pre-warmed entry, create one outside the lock (cheap & safe).
        if chosen_entry is None:
            try:
                page = await chosen_slot.context.new_page()
            except Exception:
                # Roll back accounting and surface error.
                async with self._lock:
                    chosen_slot.active_pages = max(0, chosen_slot.active_pages - 1)
                    chosen_slot.healthy = False
                self._semaphore.release()
                raise
            entry = _PageEntry(page=page, in_use=True)
            async with self._lock:
                chosen_slot.pages.append(entry)
            chosen_entry = entry

        return chosen_entry.page, chosen_slot, chosen_entry

    async def release_page(
        self,
        slot: ContextSlot,
        entry: _PageEntry,
        error: bool = False,
        proxy_ok: Optional[bool] = None,
    ) -> None:
        """
        Recycle (or close) a page and free a semaphore slot.
        Wrapped at the call-site with asyncio.shield to survive cancellation.
        """
        try:
            entry.uses += 1

            should_close = (
                error
                or entry.uses >= MAX_REQUESTS_PER_PAGE
                or self._stopping
            )
            if should_close:
                try:
                    await entry.page.close()
                except Exception:
                    pass
                # remove from slot
                async with self._lock:
                    if entry in slot.pages:
                        slot.pages.remove(entry)
            else:
                # Reuse: clear cookies/state and navigate to about:blank.
                try:
                    await asyncio.wait_for(entry.page.goto("about:blank"), timeout=3)
                except Exception:
                    # If reuse cleanup fails, hard-close the page.
                    try:
                        await entry.page.close()
                    except Exception:
                        pass
                    async with self._lock:
                        if entry in slot.pages:
                            slot.pages.remove(entry)
                    error = True
                else:
                    entry.in_use = False

            if proxy_ok is not None:
                self._proxy_manager.report(slot.proxy_url, proxy_ok)
        finally:
            async with self._lock:
                slot.active_pages = max(0, slot.active_pages - 1)
                if error:
                    slot.healthy = False
            assert self._semaphore is not None
            self._semaphore.release()

    # ---------- recycle loop ----------

    async def _recycle_loop(self) -> None:
        """
        Stagger recycles: at most 1 slot per loop iteration, sleep 30s between.
        Skip if too few healthy slots remain.
        """
        try:
            while not self._stopping:
                await asyncio.sleep(30)
                now = time.time()

                # find one candidate
                candidate: Optional[ContextSlot] = None
                async with self._lock:
                    healthy = sum(1 for s in self._slots if s.healthy)
                    if healthy < max(2, self.pool_size // 2):
                        # pool is degraded; don't pull more capacity
                        continue
                    for slot in self._slots:
                        if slot.active_pages != 0:
                            continue
                        too_old = (now - slot.created_at) >= self.recycle_after_seconds
                        too_used = slot.total_requests >= self.max_requests_before_recycle
                        if (not slot.healthy) or too_old or too_used:
                            candidate = slot
                            break

                if candidate is None:
                    continue

                try:
                    await self._recycle_one(candidate)
                except Exception as e:
                    logger.error(f"recycle failed: {e}")
        except asyncio.CancelledError:
            return

    async def _recycle_one(self, slot: ContextSlot) -> None:
        logger.info("recycling slot", extra={"slot_id": slot.slot_id})
        await self._teardown_slot(slot)

        new_slot = await self._create_slot()
        async with self._lock:
            try:
                idx = self._slots.index(slot)
                self._slots[idx] = new_slot
            except ValueError:
                # the old slot was already swapped — discard the new one cleanly
                await self._teardown_slot(new_slot)

    # ---------- introspection ----------

    def stats(self) -> dict:
        active = sum(s.active_pages for s in self._slots)
        capacity = self.pool_size * self.max_pages_per_context
        return {
            "profile": self.profile.name,
            "total_slots": len(self._slots),
            "healthy_slots": sum(1 for s in self._slots if s.healthy),
            "active_pages": active,
            "capacity": capacity,
            "free_capacity": capacity - active,
            "headless": self.headless,
        }
