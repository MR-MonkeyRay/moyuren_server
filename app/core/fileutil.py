"""临时文件原子替换落盘工具（保持与当前进程 umask 一致的文件权限）。"""

import contextlib
import os
import tempfile
import threading
from pathlib import Path

from app.core.errors import StorageError


def _read_umask() -> int:
    """无副作用地读取当前进程 umask。

    Linux 下直接解析 /proc/self/status；其他平台仅允许在模块导入阶段由主线程
    回退调用一次 os.umask，后续工作线程直接复用缓存值，避免多线程并发改写全局 umask。
    """
    try:
        for line in Path("/proc/self/status").read_text(encoding="ascii", errors="replace").splitlines():
            if line.startswith("Umask:"):
                return int(line.split()[1], 8)
    except (OSError, ValueError, IndexError):
        pass
    if threading.current_thread() is not threading.main_thread():
        raise StorageError("Cannot safely read the process umask outside the main thread")
    mask = os.umask(0)
    os.umask(mask)
    return mask


_OUTPUT_MODE = 0o666 & ~_read_umask()


def set_output_permissions(path: str | Path) -> None:
    """在原子替换前按启动时 umask 设置输出文件权限。"""
    os.chmod(path, _OUTPUT_MODE)


def write_atomic(path: Path, content: str | bytes, *, fsync: bool = False) -> None:
    """通过同目录临时文件原子替换目标文件（要求父目录已存在），失败时自动清理残留临时文件。"""
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.name}.",
            suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(content.encode("utf-8") if isinstance(content, str) else content)
            handle.flush()
            set_output_permissions(temporary)
            if fsync:
                os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            # 清理失败时保留原始的 write/chmod/replace 错误。
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
