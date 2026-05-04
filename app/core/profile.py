"""
Deployment profile resolver.

Single env var DEPLOY_PROFILE selects pool sizing:
  kvm1 : 1 vCPU / 4 GB  (Hostinger KVM1)  — ~1-2 RPS ceiling
  kvm4 : 4 vCPU / 16 GB (Hostinger KVM4)  — ~4-5 RPS ceiling
  kvm8 : 8 vCPU / 32 GB (Hostinger KVM8)  — ~11-13 RPS ceiling
  dev  : local development (headful, tiny pool)
Any individual setting can still be overridden by a same-named env var.
"""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class PoolProfile:
    name: str
    browser_pool_size: int
    max_pages_per_context: int
    max_requests_before_recycle: int
    recycle_after_seconds: int
    sem_acquire_timeout_ms: int
    headless: bool
    block_media: bool

_KVM1 = PoolProfile(
    name="kvm1",
    browser_pool_size=2,
    max_pages_per_context=2,
    max_requests_before_recycle=100,
    recycle_after_seconds=900,
    sem_acquire_timeout_ms=6000,
    headless=True,
    block_media=True,
)

_KVM4 = PoolProfile(
    name="kvm4",
    browser_pool_size=6,
    max_pages_per_context=4,
    max_requests_before_recycle=150,
    recycle_after_seconds=900,
    sem_acquire_timeout_ms=8000,
    headless=True,
    block_media=True,
)

_KVM8 = PoolProfile(
    name="kvm8",
    browser_pool_size=12,
    max_pages_per_context=6,
    max_requests_before_recycle=200,
    recycle_after_seconds=900,
    sem_acquire_timeout_ms=10000,
    headless=True,
    block_media=True,
)

# Dev profile: small pool, headful for debugging on Windows.
_DEV = PoolProfile(
    name="dev",
    browser_pool_size=2,
    max_pages_per_context=2,
    max_requests_before_recycle=50,
    recycle_after_seconds=600,
    sem_acquire_timeout_ms=8000,
    headless=False,
    block_media=False,
)

_PROFILES: dict[str, PoolProfile] = {
    "kvm1": _KVM1,
    "kvm4": _KVM4,
    "kvm8": _KVM8,
    "dev": _DEV,
}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def get_profile() -> PoolProfile:
    """Resolve the active profile, applying per-env overrides."""
    # Safe default: kvm1 (smallest). Anyone on a bigger box sets DEPLOY_PROFILE explicitly.
    name = os.getenv("DEPLOY_PROFILE", "kvm1").strip().lower()
    base = _PROFILES.get(name, _KVM1)

    return PoolProfile(
        name=base.name,
        browser_pool_size=_env_int("BROWSER_POOL_SIZE", base.browser_pool_size),
        max_pages_per_context=_env_int("MAX_PAGES_PER_CONTEXT", base.max_pages_per_context),
        max_requests_before_recycle=_env_int(
            "MAX_REQUESTS_BEFORE_RECYCLE", base.max_requests_before_recycle
        ),
        recycle_after_seconds=_env_int("RECYCLE_AFTER_SECONDS", base.recycle_after_seconds),
        sem_acquire_timeout_ms=_env_int("SEM_ACQUIRE_TIMEOUT_MS", base.sem_acquire_timeout_ms),
        headless=_env_bool("HEADLESS", base.headless),
        block_media=_env_bool("BLOCK_MEDIA", base.block_media),
    )
