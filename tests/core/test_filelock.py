"""app.core.filelock 模块测试。"""

import asyncio
from pathlib import Path

import pytest

import threading
import time

from app.core.filelock import FileLockTimeout, async_file_lock, run_in_thread_shielded


class TestAsyncFileLock:
    """async_file_lock 上下文管理器测试。"""

    @pytest.mark.asyncio
    async def test_acquire_and_release(self, tmp_path: Path) -> None:
        """锁获取后释放，应能再次获取。"""
        lock_file = tmp_path / "test.lock"

        async with async_file_lock(lock_file, timeout=1.0):
            assert lock_file.exists()

        # 释放后应能再次获取
        async with async_file_lock(lock_file, timeout=1.0):
            pass

    @pytest.mark.asyncio
    async def test_timeout_on_contention(self, tmp_path: Path) -> None:
        """锁被持有时，第二个请求应超时。"""
        lock_file = tmp_path / "test.lock"

        async def holder():
            async with async_file_lock(lock_file, timeout=5.0):
                await asyncio.sleep(2.0)

        async def waiter():
            await asyncio.sleep(0.1)  # 确保 holder 先获取
            with pytest.raises(FileLockTimeout):
                async with async_file_lock(lock_file, timeout=0.3):
                    pass

        await asyncio.gather(holder(), waiter())

    @pytest.mark.asyncio
    async def test_release_on_cancellation(self, tmp_path: Path) -> None:
        """协程被取消时，锁应正确释放。"""
        lock_file = tmp_path / "test.lock"

        async def hold_lock():
            async with async_file_lock(lock_file, timeout=5.0):
                await asyncio.sleep(10.0)  # 会被取消

        task = asyncio.create_task(hold_lock())
        await asyncio.sleep(0.1)  # 等待锁获取
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        # 取消后应能再次获取
        async with async_file_lock(lock_file, timeout=1.0):
            pass

    @pytest.mark.asyncio
    async def test_invalid_timeout(self, tmp_path: Path) -> None:
        """负数 timeout 应抛出 ValueError。"""
        with pytest.raises(ValueError, match="timeout must be non-negative"):
            async with async_file_lock(tmp_path / "test.lock", timeout=-1):
                pass

    @pytest.mark.asyncio
    async def test_invalid_poll_interval(self, tmp_path: Path) -> None:
        """非正数 poll_interval 应抛出 ValueError。"""
        with pytest.raises(ValueError, match="poll_interval must be positive"):
            async with async_file_lock(tmp_path / "test.lock", poll_interval=0):
                pass


    @pytest.mark.asyncio
    async def test_shielded_thread_finishes_before_file_lock_releases_on_cancel(
        self, tmp_path: Path
    ) -> None:
        """协程被取消时，应等待底层写盘线程执行完毕后再释放外层文件锁。"""
        lock_file = tmp_path / "critical.lock"
        target_file = tmp_path / "state.txt"
        thread_started = threading.Event()
        events: list[str] = []

        def slow_write() -> None:
            thread_started.set()
            time.sleep(0.15)
            target_file.write_text("committed", encoding="utf-8")
            events.append("write_done")

        async def writer() -> None:
            async with async_file_lock(lock_file, timeout=2.0):
                try:
                    await run_in_thread_shielded(slow_write)
                finally:
                    events.append("lock_exiting")

        task = asyncio.create_task(writer())
        await asyncio.to_thread(thread_started.wait, 1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert events == ["write_done", "lock_exiting"]
        assert target_file.read_text(encoding="utf-8") == "committed"

    @pytest.mark.asyncio
    async def test_timeout_truncates_sleep_to_remaining_budget(self, tmp_path: Path) -> None:
        """剩余超时预算小于轮询间隔时不应额外多睡整个 poll_interval。"""
        lock_file = tmp_path / "tight.lock"
        loop = asyncio.get_running_loop()

        async with async_file_lock(lock_file, timeout=2.0):
            t0 = loop.time()
            with pytest.raises(FileLockTimeout):
                async with async_file_lock(lock_file, timeout=0.06, poll_interval=0.5):
                    pass
            elapsed = loop.time() - t0
            assert elapsed < 0.25
