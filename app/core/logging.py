"""日志配置模块。"""

import logging
from logging.handlers import RotatingFileHandler
import sys
from pathlib import Path

from app.core.config import LoggingConfig


def _reset_logger_handlers(target_logger: logging.Logger) -> None:
    """清理目标 logger 已挂载的 handler，并安全关闭文件句柄。

    Args:
        target_logger: 待清理的 logger 实例。

    Side Effects:
        关闭旧 FileHandler 并清空 target_logger.handlers。
    """
    existing = list(target_logger.handlers)
    target_logger.handlers.clear()
    for handler in existing:
        if isinstance(handler, logging.FileHandler):
            handler.close()


def setup_logging(config: LoggingConfig, logger_name: str | None = None) -> logging.Logger:
    """配置日志：统一接管应用命名空间与 Uvicorn 日志，复用共享轮转文件句柄。

    Args:
        config: 日志配置。
        logger_name: 主 logger 名称；为 None 时配置并返回 root logger。

    Returns:
        logging.Logger: 配置好的主 logger 实例。

    Side Effects:
        重置主 logger、``app`` 命名空间及 Uvicorn 相关 logger 的 handlers。
    """
    level = getattr(logging, config.level, logging.INFO)
    formatter = logging.Formatter(
        fmt="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(level)
    console_handler.setFormatter(formatter)

    file_handler: RotatingFileHandler | None = None
    file_path_str = config.file.strip()
    if file_path_str:
        log_file_path = Path(file_path_str)
        log_file_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_file_path,
            maxBytes=config.max_bytes,
            backupCount=config.backup_count,
            encoding="utf-8",
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)

    # 收集需要统一挂载共享 handler 的顶层命名空间，避免 app.* 模块日志落入黑洞
    managed_names: list[str | None] = [logger_name]
    if logger_name is not None and logger_name != "app" and not logger_name.startswith("app."):
        managed_names.append("app")
    managed_names.extend(["uvicorn", "uvicorn.error", "uvicorn.access"])

    seen_loggers: set[int] = set()
    for name in managed_names:
        target = logging.getLogger(name)
        if id(target) in seen_loggers:
            continue
        seen_loggers.add(id(target))

        _reset_logger_handlers(target)
        target.setLevel(level)
        if name is not None:
            # 顶层受管命名空间不向 root 传播，避免重复输出；其子模块（如 app.services.*）正常冒泡至此
            target.propagate = False
        target.addHandler(console_handler)
        if file_handler is not None:
            target.addHandler(file_handler)

    return logging.getLogger(logger_name)
