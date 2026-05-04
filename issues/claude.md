Now I have everything I need. This is a deep and honest review.I've done a deep read of all 5 files. Here's a thorough, unbiased audit. This is solid foundational work — you've clearly thought through several real production problems — but there are **critical bugs** that will cause silent failures at scale, and architecture gaps that make 1M/day on this design unrealistic without changes.

---

## What's actually good

The pool design using persistent contexts (not browsers) with `patchright` is the right call for anti-detection. The circuit breaker per domain is well-placed in `app.state`, not module-level (that was correctly fixed). The concurrent startup with `asyncio.gather` for context creation is efficient. The `domcontentloaded` + wait-for-selector strategy for Indian SPAs (not `networkidle`) is exactly right — `networkidle` on Amazon/Flipkart/Myntra will timeout 100% of the time because they never stop background XHR. Good instinct there.

---

## Critical bugs that WILL cause production failure

**Bug 1 — `new_page()` is called inside the lock (serializes everything)**

This is the most damaging issue in the codebase:

```python
async with self._lock:
    for slot in self._slots:
        if slot.active_pages < self.max_pages_per_context and slot.healthy:
            slot.active_pages += 1
            page = await slot.context.new_page()  # ← lock held here!
            return page, slot
```

`new_page()` takes 50–200ms in Chrome. The lock is held for that entire duration, which means every other coroutine waiting to acquire a page is completely blocked in serial. At 60 concurrent requests, you're looking at page acquisition becoming a sequential queue with up to 60 × 150ms = **9 seconds of pure waiting** before a page is even handed out. Fix: increment `active_pages` inside the lock, release the lock, then call `new_page()` outside it.

**Bug 2 — Semaphore leak on batch timeout (pool slowly starves to death)**

In the batch router:
```python
except asyncio.TimeoutError:
    for task, target in zip(tasks, req.targets):
        if task.done() and not task.exception():
            results.append(task.result())
        else:
            task.cancel()  # ← CancelledError raised at next await in _run_single
```

When `task.cancel()` fires, a `CancelledError` propagates into `_run_single`, which has a `finally` block that calls `await pool.release_page(page, slot, error=True)`. But `release_page` itself contains `await page.close()` and then `self._semaphore.release()`. If `CancelledError` interrupts `page.close()` (which is very likely), the semaphore release at the bottom never happens. After enough batch timeouts, the semaphore count silently drains to zero and the pool **permanently accepts no new requests without restarting**. Fix: use `asyncio.shield(pool.release_page(...))` in the finally block, or restructure release to be non-cancellable.

**Bug 3 — `headless=False` requires a display server on Linux**

```python
headless=False,  # in _create_slot
```

On a production Linux server there is no display. Chrome will crash immediately on launch with `error: cannot open display`. Either use `headless=True` (and rely on patchright's CDP stealth patches, which work in headless mode too), or document and set up Xvfb. There's also a leftover dev flag:
```python
reload=True  # in uvicorn.run()
```
This causes a second process to be spawned for file watching in production — remove it.

---

## Major architecture problems for 1M/day

**The math is tight with no headroom.** 1M/day = ~11.6 req/s sustained. Your pool has 20 × 3 = 60 concurrent pages. If average scrape time is 5s, theoretical max throughput is 60/5 = 12 req/s — you're right at the edge with zero burst capacity. Any spike kills you.

**No request queue / backpressure.** When all 60 slots are busy, incoming requests block on `asyncio.Semaphore.acquire()`. There's no timeout on that wait and no way to reject early. A traffic burst fills your asyncio event loop with thousands of suspended coroutines. You need at minimum a semaphore acquisition timeout (`asyncio.wait_for(sem.acquire(), timeout=X)`), and ideally a Redis-backed queue (ARQ, RQ, or Celery) so requests survive service restarts and you can scale workers horizontally.

**In-memory state can't scale horizontally.** Your circuit breaker and browser pool both live in process memory. To handle 1M/day you'll need multiple instances behind a load balancer, but each instance has its own isolated circuit breaker state. A domain that's blocking on instance A keeps getting hammered by instances B, C, D. The circuit breaker needs a shared Redis backend.

**No retry logic.** At 11.6 RPS, even a 1% transient error rate is 10,000 lost requests per day. There's zero automatic retry on non-block failures. Add exponential backoff with jitter for network errors, with a max of 2–3 attempts.

**Hardcoded CSS selectors will break silently.** Flipkart's `._30jeq3` is an auto-generated utility class that changes on every major frontend deploy. Same risk for Nykaa's `.css-xrzmfa`. When they change, scrapes silently proceed without waiting for the right element, returning partial HTML with no error. These need a maintenance strategy — either healthcheck endpoints that verify selectors still work, or fallback chains.

**No observability.** At this scale you're flying blind without per-domain success rates, p95/p99 latency, circuit breaker trip counts, semaphore wait time, and slot recycle rates. None of these are tracked. Add Prometheus counters at minimum.

**`_recycle_loop` thundering herd.** If 10 slots all hit `max_requests_before_recycle` at the same time (common after a load spike), all 10 fire `_create_slot()` simultaneously. Each `_create_slot()` launches a Chrome context (~200MB RAM + CPU spike). At 10 concurrent launches this can OOM the host. Stagger recycling: process one slot per loop iteration with a short sleep between each.

---

## Performance gaps

**No page reuse.** Every request does `new_page()` → scrape → `page.close()`. Page creation costs 50–200ms per request. You're paying this on every single one of the 1M daily requests — that's 50,000–200,000 seconds of pure overhead per day. Navigating an existing page to `about:blank` and reusing it is significantly faster, though it needs careful cleanup (cookies, local storage, event listeners).

**`execute_actions` types character by character.** `page.type()` in a loop with `asyncio.sleep(0.05-0.15)` per character is realistic for human simulation but at scale it adds seconds per action sequence. Use `page.fill()` to set the full value first and only use `page.type()` when keystroke events are specifically needed.

**Human scroll adds 2.7–6.4 seconds minimum** (`8 × random(0.3, 0.8)` + 0.3s). Fine for stealthiness but at this volume, use scroll selectively and only when `target.scroll=True`, and consider reducing to 4–5 scrolls for most pages.

---

## Production checklist gaps

- No API authentication — `allow_origins=["*"]` with no keys, any client can hammer your pool
- `curl_cffi` in requirements.txt but unused in visible code — either use it (it's excellent for non-JS pages, far cheaper than a full browser) or remove it
- `asyncio.WindowsSelectorEventLoopPolicy` is set in `__main__` — on production Linux this does nothing, but you should explicitly use `uvloop` (`pip install uvloop`, `loop="uvloop"` in uvicorn) for 2–4× better event loop throughput
- No `robots.txt` compliance or crawl delay logic — at 1M req/day on Indian e-commerce sites this is a legal/ToS risk depending on your use case
- No health degradation alerting — `pool.stats()` is exposed at `/health` but nothing alerts if `healthy_slots` drops below a threshold

---Click any box in the diagram for fix guidance on that specific issue.

---

## Priority fix order

Fix the three critical bugs first — they'll cause silent production failures regardless of everything else. Then tackle the architecture gaps before going live at scale. The performance items can be iterative.

The actual path to a reliable 1M/day architecture looks like: fix the lock bug → add semaphore acquisition timeout → move to Redis-backed queue (ARQ is a good fit with asyncio) → add uvloop → add Prometheus → build a selector health-check that auto-alerts when your known selectors go stale.

The bones of this scraper are solid. The instincts around patchright, persistent contexts, domain-aware wait strategy, and circuit breaking are all correct. The bugs are fixable — they're concurrency edge cases that only show up under production load, which is exactly why you want to find them now.