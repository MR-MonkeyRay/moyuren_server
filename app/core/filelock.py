"""基于 fcntl.flock 的异步文件锁与写临界区线程保护实现。

仅支持 Unix 系统（fcntl），结合进程内 asyncio.Lock 公平排队与非阻塞 flock 轮询实现跨协程/跨进程互斥。
fd 在事件循环线程同步打开/关闭，避免 thread-local 和取消泄漏问题。
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import errno
import logging
import os
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

try:
    import fcntl
except ImportError as e:
    raise RuntimeError(
        "async_file_lock requires fcntl (Unix only). "
        "Windows is not supported."
    ) from e

logger = logging.getLogger(__name__)

# 同进程多协程竞争同一锁路径时前置 FIFO 排队，减少多余 fd 与轮询开销
_inproc_locks: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()


class FileLockError(Exception):
    """文件锁基础异常。"""


class FileLockTimeout(FileLockError):
    """文件锁获取超时。"""


async def run_in_thread_shielded[T](
    func: Callable[..., T], /, *args: Any, **kwargs: Any
) -> T:
    """在工作线程中执行关键落盘操作；若协程被取消，等待线程执行完毕后再传播取消。

    用于文件锁临界区内的原子写盘或变体写入，防止外层协程取消后提前释放 flock
    而底层 OS 线程仍在后台覆盖目标文件。

    Args:
        func: 要在工作线程执行的同步函数。
        *args: 位置参数。
        **kwargs: 关键字参数。

    Returns:
        同步函数的返回值。
    """
    task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


@asynccontextmanager
async def async_file_lock(
    lock_path: Path,
    timeout: float = 5.0,
    poll_interval: float = 0.05,
) -> AsyncIterator[None]:
    """异步文件锁上下文管理器。

    Args:
        lock_path: 锁文件路径。
        timeout: 获取锁的超时时间（秒），默认 5.0。
        poll_interval: 跨进程锁轮询间隔（秒），默认 0.05。

    Raises:
        ValueError: timeout 小于 0 或 poll_interval 小于等于 0。
        FileLockTimeout: 超时未能获取锁。
        FileLockError: 创建锁目录/文件或调用 flock 失败。
    """
    if timeout < 0:
        raise ValueError(f"timeout must be non-negative, got {timeout}")
    if poll_interval <= 0:
        raise ValueError(f"poll_interval must be positive, got {poll_interval}")

    loop = asyncio.get_running_loop()
    start_time = loop.time()

    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        # 归一化软链接与相对路径，确保指向同一文件的不同 Path 共享同一把进程内锁
        resolved_key = lock_path.resolve()
    except OSError as e:
        raise FileLockError(f"Failed to create lock file {lock_path}: {e}") from e

    inproc_lock = _inproc_locks.get(resolved_key)
    if inproc_lock is None:
        inproc_lock = asyncio.Lock()
        _inproc_locks[resolved_key] = inproc_lock

    if not inproc_lock.locked():
        await inproc_lock.acquire()
    elif timeout == 0:
        raise FileLockTimeout(f"Failed to acquire lock {lock_path} within {timeout}s")
    else:
        try:
            await asyncio.wait_for(inproc_lock.acquire(), timeout=timeout)
        except TimeoutError as e:
            raise FileLockTimeout(
                f"Failed to acquire lock {lock_path} within {timeout}s"
            ) from e

    fd: int | None = None
    acquired = False
    try:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        except OSError as e:
            raise FileLockError(f"Failed to create lock file {lock_path}: {e}") from e

        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as e:
                if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):
                    raise FileLockError(f"Failed to acquire lock {lock_path}: {e}") from e

                # 进程内排队耗时计入总 timeout，剩余时间预算继续用于跨进程 flock 轮询
                remaining = timeout - (loop.time() - start_time)
                if remaining <= 0:
                    raise FileLockTimeout(
                        f"Failed to acquire lock {lock_path} within {timeout}s"
                    ) from None

                await asyncio.sleep(min(poll_interval, remaining))

        yield

    finally:
        # 先解内核 flock 并关闭 fd，最后释放进程内锁，避免同进程下一等待者提前自旋
        if acquired and fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError as e:
                logger.warning("Failed to unlock %s: %s", lock_path, e)

        if fd is not None:
            try:
                os.close(fd)
            except OSError as e:
                logger.warning("Failed to close lock file descriptor %s: %s", lock_path, e)

        inproc_lock.release()
