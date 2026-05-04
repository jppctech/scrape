"""
ScrapeEngine — production rewrite.

Design rules:
  - NEVER use networkidle on Indian e-com SPAs. They keep XHR alive forever.
  - Always: page.goto(..., wait_until="domcontentloaded") + wait_for_selector
    on a per-domain selector loaded from selectors.json.
  - Default scroll=False (saves 2-6s); only enable when caller asks.
  - Default actions use page.fill (instant); only char-by-char `type` if
    `simulate_keystrokes=True` is set on the action.
  - Per-URL hard cap is enforced by the CALLER via asyncio.wait_for so a hung
    Chrome doesn't break the SSE 12s session ceiling.
  - Block detection covers status codes + common challenge-page text.
"""
from __future__ import annotations

import asyncio
import base64
import random
import re
import time
from typing import Any, Optional

from patchright.async_api import Page, TimeoutError as PWTimeout

from app.core.logger import logger
from app.core.selectors import registry as selector_registry
from app.models.schemas import ScrapeResult, ScrapeTarget, WaitStrategy


# ---------- block detection ----------

BLOCK_PATTERNS = [
    re.compile(r"access denied", re.I),
    re.compile(r"captcha", re.I),
    re.compile(r"robot check|bot check", re.I),
    re.compile(r"cloudflare ray id", re.I),
    re.compile(r"checking your browser", re.I),
    re.compile(r"just a moment\.\.\.", re.I),
    re.compile(r"please verify you are human", re.I),
    re.compile(r"type the characters you see", re.I),         # Amazon
    re.compile(r"enter the characters you see below", re.I),
    re.compile(r"reference #\d+\.\d+", re.I),                 # Akamai
    re.compile(r"ddos protection by", re.I),
    re.compile(r"are you a human|are you a robot", re.I),
]
BLOCK_STATUS_CODES = {401, 403, 406, 429, 451, 503}


def is_blocked(html: str, status_code: Optional[int]) -> bool:
    if status_code in BLOCK_STATUS_CODES:
        return True
    if not html or len(html) < 500:
        return True
    head = html[:8000]
    return any(p.search(head) for p in BLOCK_PATTERNS)


# ---------- scroll & actions ----------

async def human_scroll(page: Page, scroll_count: int = 5) -> None:
    """
    Smooth scroll using actual page scrollHeight. Reduced from 8 to 5 steps
    to keep total cost <2s in normal cases.
    """
    try:
        scroll_height = await page.evaluate("() => document.body.scrollHeight")
        if scroll_height < 100:
            scroll_height = 3000
        step = max(1, scroll_height // scroll_count)
        for i in range(scroll_count):
            target = min(step * (i + 1), scroll_height)
            await page.evaluate(
                f"window.scrollTo({{top: {target}, behavior: 'smooth'}})"
            )
            await asyncio.sleep(random.uniform(0.2, 0.45))
        await page.evaluate("window.scrollTo({top: 0, behavior: 'auto'})")
    except Exception as e:
        logger.debug(f"scroll non-fatal: {e}")


async def execute_actions(page: Page, actions: list[dict[str, Any]]) -> None:
    for action in actions:
        t = action.get("type")
        try:
            if t == "click":
                await page.click(action["selector"], timeout=4000)
                await asyncio.sleep(random.uniform(0.2, 0.5))
            elif t == "type":
                selector = action["selector"]
                text = action.get("text", "")
                if action.get("simulate_keystrokes"):
                    await page.fill(selector, "")
                    for char in text:
                        await page.type(selector, char)
                        await asyncio.sleep(random.uniform(0.04, 0.1))
                else:
                    await page.fill(selector, text)
            elif t == "press":
                await page.keyboard.press(action.get("key", "Enter"))
            elif t == "wait":
                await asyncio.sleep(min(action.get("ms", 500), 3000) / 1000)
            elif t == "scroll_to":
                el = await page.query_selector(action["selector"])
                if el:
                    await el.scroll_into_view_if_needed()
            elif t == "hover":
                await page.hover(action["selector"], timeout=3000)
            elif t == "select":
                await page.select_option(action["selector"], action.get("value", ""))
        except Exception as e:
            logger.debug(f"action '{t}' non-fatal: {e}")


# ---------- wait strategy ----------

async def resolve_wait(page: Page, target: ScrapeTarget) -> None:
    """
    Resolve domcontentloaded + the right selector. Never networkidle.
    """
    strategy = target.wait_strategy
    timeout = target.timeout_ms
    sels = selector_registry.for_url(target.url)
    effective_selector = target.wait_selector or sels.wait

    if strategy == WaitStrategy.selector:
        await page.wait_for_load_state("domcontentloaded", timeout=timeout)
        if effective_selector:
            try:
                await page.wait_for_selector(
                    effective_selector,
                    state="visible",
                    timeout=min(timeout, 8000),
                )
            except PWTimeout:
                logger.debug(
                    "selector not found — proceeding with current DOM",
                    extra={"selector": effective_selector, "url": target.url},
                )

    elif strategy == WaitStrategy.load:
        await page.wait_for_load_state("load", timeout=timeout)
        if effective_selector:
            try:
                await page.wait_for_selector(
                    effective_selector,
                    state="visible",
                    timeout=min(timeout, 6000),
                )
            except PWTimeout:
                pass

    elif strategy == WaitStrategy.domcontentloaded:
        await page.wait_for_load_state("domcontentloaded", timeout=timeout)

    elif strategy == WaitStrategy.timeout:
        await page.wait_for_load_state("domcontentloaded", timeout=timeout)
        if target.wait_ms > 0:
            await asyncio.sleep(target.wait_ms / 1000)
        return

    if target.wait_ms > 0 and strategy != WaitStrategy.timeout:
        await asyncio.sleep(target.wait_ms / 1000)


# ---------- main scrape ----------

async def scrape_page(page: Page, target: ScrapeTarget) -> ScrapeResult:
    """
    Single attempt against a Page. Caller is expected to wrap with
    asyncio.wait_for for a hard wall-clock cap.
    """
    start = time.time()
    status_code: Optional[int] = None

    try:
        resp = await page.goto(
            target.url,
            wait_until="domcontentloaded",
            timeout=target.timeout_ms,
        )
        status_code = resp.status if resp else None

        await resolve_wait(page, target)

        if target.actions:
            await execute_actions(page, target.actions)

        if target.scroll:
            await human_scroll(page)

        html = await page.content()
        title = await page.title()
        blocked = is_blocked(html, status_code)

        # extract_selector (manual override) takes precedence; otherwise registry default.
        extract_sel = target.extract_selector or selector_registry.for_url(target.url).extract
        extracted: Optional[str] = None
        if extract_sel and not blocked:
            try:
                el = await page.query_selector(extract_sel)
                if el:
                    extracted = await el.inner_html()
            except Exception as e:
                logger.debug(f"extract_selector failed: {e}")

        screenshot_b64: Optional[str] = None
        if target.return_screenshot:
            try:
                img = await page.screenshot(type="jpeg", quality=60, full_page=False)
                screenshot_b64 = base64.b64encode(img).decode()
            except Exception as e:
                logger.debug(f"screenshot non-fatal: {e}")

        text: str = ""
        try:
            text = await page.evaluate("() => document.body?.innerText || ''")
        except Exception:
            pass

        ms = int((time.time() - start) * 1000)
        return ScrapeResult(
            url=target.url,
            success=not blocked,
            status_code=status_code,
            html=html if not blocked else None,
            text=text[:150000] if not blocked else None,
            title=title,
            screenshot_b64=screenshot_b64,
            extracted=extracted,
            blocked=blocked,
            duration_ms=ms,
        )

    except PWTimeout:
        return ScrapeResult(
            url=target.url,
            success=False,
            status_code=status_code,
            error=f"timeout after {target.timeout_ms}ms",
            duration_ms=int((time.time() - start) * 1000),
        )
    except Exception as e:
        return ScrapeResult(
            url=target.url,
            success=False,
            status_code=status_code,
            error=str(e),
            duration_ms=int((time.time() - start) * 1000),
        )