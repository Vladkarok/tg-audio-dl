"""One lock per key: mutual exclusion, cleanup, and reentrancy."""

from __future__ import annotations

import asyncio

import pytest

from src.utils.keyed_lock import KeyedLock


class TestMutualExclusion:
    async def test_the_same_key_runs_one_at_a_time(self) -> None:
        locks = KeyedLock()
        order: list[str] = []

        async def worker(name: str) -> None:
            async with locks.hold("k"):
                order.append(f"{name}-in")
                await asyncio.sleep(0)
                order.append(f"{name}-out")

        await asyncio.gather(worker("a"), worker("b"))

        assert order in (
            ["a-in", "a-out", "b-in", "b-out"],
            ["b-in", "b-out", "a-in", "a-out"],
        )

    async def test_different_keys_do_not_block_each_other(self) -> None:
        locks = KeyedLock()
        started = asyncio.Event()

        async def hold_a() -> None:
            async with locks.hold("a"):
                started.set()
                await asyncio.sleep(0.05)

        async def hold_b() -> None:
            await started.wait()
            async with locks.hold("b"):
                pass  # would time out if "a" blocked it

        await asyncio.wait_for(asyncio.gather(hold_a(), hold_b()), timeout=1)


class TestCleanup:
    async def test_an_entry_is_dropped_once_nobody_holds_it(self) -> None:
        locks = KeyedLock()
        async with locks.hold("k"):
            assert len(locks) == 1
        assert len(locks) == 0

    async def test_a_waiter_keeps_the_entry_alive(self) -> None:
        locks = KeyedLock()
        release = asyncio.Event()

        async def holder() -> None:
            async with locks.hold("k"):
                await release.wait()

        async def waiter() -> None:
            async with locks.hold("k"):
                pass

        h = asyncio.create_task(holder())
        await asyncio.sleep(0)
        w = asyncio.create_task(waiter())
        await asyncio.sleep(0)

        assert len(locks) == 1  # both the holder and the waiter
        release.set()
        await asyncio.gather(h, w)
        assert len(locks) == 0

    async def test_an_error_inside_the_block_still_releases(self) -> None:
        locks = KeyedLock()
        with pytest.raises(RuntimeError):
            async with locks.hold("k"):
                raise RuntimeError("boom")
        assert len(locks) == 0
        async with locks.hold("k"):  # would hang if the lock leaked
            pass


class TestReentrancy:
    async def test_a_plain_lock_would_deadlock_on_itself(self) -> None:
        locks = KeyedLock()
        async with locks.hold("k"):
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(_take(locks, "k"), timeout=0.05)

    async def test_a_reentrant_lock_lets_the_holder_back_in(self) -> None:
        locks = KeyedLock(reentrant=True)
        async with locks.hold("k"), locks.hold("k"):
            assert locks.is_held_by_current_task("k")
        assert len(locks) == 0

    async def test_reentry_still_excludes_other_tasks(self) -> None:
        locks = KeyedLock(reentrant=True)
        inner_done = asyncio.Event()
        other_ran = False

        async def holder() -> None:
            async with locks.hold("k"):
                async with locks.hold("k"):
                    await asyncio.sleep(0.05)
                inner_done.set()
                await asyncio.sleep(0.05)

        async def other() -> None:
            nonlocal other_ran
            async with locks.hold("k"):
                other_ran = True

        o = asyncio.create_task(other())
        await asyncio.gather(holder(), o)
        # The other task only got in after the holder left entirely.
        assert inner_done.is_set() and other_ran

    async def test_a_different_task_is_not_the_holder(self) -> None:
        locks = KeyedLock(reentrant=True)
        async with locks.hold("k"):

            async def elsewhere() -> bool:
                return locks.is_held_by_current_task("k")

            assert await asyncio.create_task(elsewhere()) is False


async def _take(locks: KeyedLock, key: str) -> None:
    async with locks.hold(key):
        pass


class TestRegistryView:
    async def test_a_held_key_is_reported_as_present(self) -> None:
        locks = KeyedLock()
        assert "k" not in locks
        async with locks.hold("k"):
            assert "k" in locks
        assert "k" not in locks


class TestTheLockAlwaysLocks:
    async def test_it_still_excludes_when_there_is_no_current_task(
        self, monkeypatch
    ) -> None:
        """Outside a task current_task() is None, and so is a fresh holder.

        Comparing the two directly made the reentrant fast path match, and the
        block then ran without taking the lock at all.
        """
        monkeypatch.setattr(asyncio, "current_task", lambda: None)
        locks = KeyedLock(reentrant=True)
        peak = 0
        inside = 0

        async def worker() -> None:
            nonlocal peak, inside
            async with locks.hold("k"):
                inside += 1
                peak = max(peak, inside)
                await asyncio.sleep(0)
                inside -= 1

        await asyncio.gather(worker(), worker())

        assert peak == 1, "the lock let two callers in at once"

    async def test_a_fresh_key_is_really_acquired(self) -> None:
        locks = KeyedLock(reentrant=True)
        async with locks.hold("fresh"):
            assert locks.is_held_by_current_task("fresh")
