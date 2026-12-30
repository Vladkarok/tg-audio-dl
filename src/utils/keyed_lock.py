"""One lock per key, created on demand and dropped when nobody holds it.

Several places serialise work per media id: the download path, the cache's S3
backfill, the bot's cache-check-to-upload sequence. They all want the same
thing, a lock that exists only while someone is using it, so a long-lived bot
does not accumulate a lock per track it has ever seen.

A reentrant instance also lets the task that holds a key re-enter it. Without
that, a function holding the lock cannot call one that takes it, and the
constraint spreads into the interfaces of everything in between, as flags and
"call the _locked variant instead" comments.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field


@dataclass
class _Entry:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Callers holding or waiting for the lock. The entry is dropped at zero.
    users: int = 0
    holder: asyncio.Task[object] | None = None


class KeyedLock:
    """Locks keyed by a string, with no bookkeeping left behind.

    Dict mutations here are synchronous (no ``await`` between a read and the
    matching write), so asyncio's cooperative scheduling keeps them race-free
    without a guard lock of their own.
    """

    def __init__(self, *, reentrant: bool = False) -> None:
        self._reentrant = reentrant
        self._entries: dict[str, _Entry] = {}

    def is_held_by_current_task(self, key: str) -> bool:
        """True when the running task already holds *key*."""
        entry = self._entries.get(key)
        return entry is not None and entry.holder is asyncio.current_task()

    @contextlib.asynccontextmanager
    async def hold(self, key: str) -> AsyncIterator[None]:
        """Hold *key* for the duration of the block.

        On a reentrant lock, a task that already holds *key* passes straight
        through: it is alone inside the block either way.
        """
        entry = self._entries.get(key)
        if entry is None:
            entry = self._entries[key] = _Entry()

        current = asyncio.current_task()
        # `current is not None` matters: outside a task current_task() is None,
        # and so is holder for a key nobody holds, so `holder is current` would
        # be true and the block would run without the lock at all.
        if self._reentrant and current is not None and entry.holder is current:
            yield
            return

        entry.users += 1
        try:
            async with entry.lock:
                entry.holder = asyncio.current_task()
                try:
                    yield
                finally:
                    entry.holder = None
        finally:
            entry.users -= 1
            if entry.users == 0 and self._entries.get(key) is entry:
                del self._entries[key]

    def __contains__(self, key: object) -> bool:
        """True while *key* is held or waited on."""
        return key in self._entries

    def __len__(self) -> int:
        """How many keys are currently held or waited on (for tests)."""
        return len(self._entries)

    def clear(self) -> None:
        """Drop all entries. For tests between cases."""
        self._entries.clear()
