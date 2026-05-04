"""
DeepScraper entrypoint.

- Profile-driven pool sizing (DEPLOY_PROFILE=kvm4|kvm8|dev).
- uvloop on Linux for ~2-4x event-loop throughput; default loop on Windows.
- Headless is decided by the profile (True on prod profiles).
- No `reload=True` here — that doubles browser memory in production.
"""
from __future__ import annotations

import os
import platform
from contextlib import asynccontextmanager

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.core.browser_pool import BrowserPool
from app.core.circuit_breaker import CircuitBreaker
from app.core.logger import logger
from app.core.profile import get_profile
from app.routers import scrape

load_dotenv()


@asynccontextmanager
async def lifespan(app: FastAPI):
    profile = get_profile()
    logger.info("starting DeepScraper", extra={"profile": profile.name})

    pool = BrowserPool(profile=profile)
    await pool.start()
    app.state.pool = pool
    app.state.profile = profile
    app.state.circuit_breaker = CircuitBreaker(
        failure_threshold=5,
        window_seconds=60,
        reset_timeout=300,
    )
    try:
        yield
    finally:
        logger.info("shutting down DeepScraper")
        await pool.shutdown()


app = FastAPI(title="DeepScraper", version="2.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(scrape.router, prefix="/api/v1")


@app.get("/health")
async def health(request: Request):
    return {
        "status": "ok",
        "pool": request.app.state.pool.stats(),
        "circuit_breaker": request.app.state.circuit_breaker.status(),
        "profile": request.app.state.profile.name,
    }


def _pick_loop() -> str:
    """Return the uvicorn `loop` argument best for the current OS."""
    if platform.system() == "Linux":
        try:
            import uvloop  # noqa: F401
            return "uvloop"
        except ImportError:
            return "asyncio"
    # Windows / macOS dev — let uvicorn pick the default.
    return "asyncio"


if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "8000")),
        workers=1,  # browser pool is in-process; multi-worker would multiply memory
        loop=_pick_loop(),
        log_level=os.getenv("LOG_LEVEL", "info").lower(),
        reload=False,
    )