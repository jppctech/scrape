"""
Smoke test (not a pytest) — boot the real BrowserPool once and shut it down.

Run:  .\venv\Scripts\python.exe -m tests.smoke_boot_pool

This is intentionally NOT auto-discovered by pytest because it launches real
Chromium. Keep it as a manual verification step.
"""
from __future__ import annotations

import asyncio
import os

os.environ.setdefault("DEPLOY_PROFILE", "dev")  # smallest pool (2 ctx)
os.environ.setdefault("HEADLESS", "true")       # force headless for CI boxes


async def main() -> None:
    from app.core.browser_pool import BrowserPool
    from app.core.profile import get_profile

    pool = BrowserPool(profile=get_profile())
    await pool.start()
    print("pool.stats():", pool.stats())
    try:
        page, slot, entry = await pool.acquire_page()
        try:
            resp = await page.goto("https://example.com", wait_until="domcontentloaded", timeout=10000)
            print("example.com status:", resp.status if resp else None, "title:", await page.title())
        finally:
            await asyncio.shield(pool.release_page(slot, entry, error=False, proxy_ok=True))
    finally:
        await pool.shutdown()
    print("OK")


if __name__ == "__main__":
    asyncio.run(main())
