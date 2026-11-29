"""Shared test doubles."""

from __future__ import annotations

from unittest.mock import AsyncMock

from src.cache.base import CacheBackend
from src.cache.memory import InMemoryCache

_CACHE_METHODS = tuple(
    name
    for name, value in vars(CacheBackend).items()
    if callable(value) and not name.startswith("_")
)


def spy_cache(cache: InMemoryCache | None = None) -> InMemoryCache:
    """A real InMemoryCache whose interface methods are recording AsyncMocks.

    Each method still runs the real implementation (``wraps``), so a method a
    test did not stub behaves like an empty cache. Tests can still replace one
    method with their own AsyncMock, and assert on calls as before.
    """
    cache = cache if cache is not None else InMemoryCache()
    for name in _CACHE_METHODS:
        setattr(cache, name, AsyncMock(wraps=getattr(cache, name)))
    return cache
