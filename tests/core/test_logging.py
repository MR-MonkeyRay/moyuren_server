"""日志初始化、命名空间覆盖与文件轮转单元测试。"""

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest

from app.core.config import LoggingConfig
from app.core.logging import setup_logging


@pytest.fixture(autouse=True)
def _restore_managed_loggers():
    """测试前后隔离并清理受管 logger 状态，不影响其他测试对 caplog 的捕获。"""
    names = ["moyuren", "app", "uvicorn", "uvicorn.error", "uvicorn.access"]
    snapshots = {
        name: (
            logging.getLogger(name).level,
            logging.getLogger(name).propagate,
            list(logging.getLogger(name).handlers),
        )
        for name in names
    }
    yield
    for name, (lvl, prop, handlers) in snapshots.items():
        lg = logging.getLogger(name)
        for h in list(lg.handlers):
            if h not in handlers and isinstance(h, logging.FileHandler):
                h.close()
        lg.handlers = handlers
        lg.setLevel(lvl)
        lg.propagate = prop


def test_setup_logging_captures_app_module_child_loggers_and_shares_single_file_handler(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """校验传入 moyuren 时 app.* 子模块日志不丢失，且所有受管 logger 共享唯一轮转句柄。"""
    log_file = tmp_path / "logs" / "app.log"
    cfg = LoggingConfig(level="INFO", file=str(log_file), max_bytes=4096, backup_count=2)

    main_logger = setup_logging(cfg, logger_name="moyuren")
    child_logger = logging.getLogger("app.services.browser")

    main_logger.info("mainboot-ready")
    child_logger.info("chromium-launched")

    for h in main_logger.handlers:
        h.flush()

    captured = capsys.readouterr().out
    assert captured.count("mainboot-ready") == 1
    assert captured.count("chromium-launched") == 1

    file_content = log_file.read_text(encoding="utf-8")
    assert "moyuren - INFO - mainboot-ready" in file_content
    assert "app.services.browser - INFO - chromium-launched" in file_content

    file_handlers = {
        id(h)
        for name in ("moyuren", "app", "uvicorn", "uvicorn.error", "uvicorn.access")
        for h in logging.getLogger(name).handlers
        if isinstance(h, RotatingFileHandler)
    }
    assert len(file_handlers) == 1


def test_setup_logging_rotates_file_when_exceeding_max_bytes(tmp_path: Path) -> None:
    """校验超出 max_bytes 后触发日志文件轮转且保留备份文件。"""
    log_file = tmp_path / "rotate.log"
    cfg = LoggingConfig(level="INFO", file=str(log_file), max_bytes=256, backup_count=2)
    lg = setup_logging(cfg, logger_name="moyuren")

    for idx in range(15):
        lg.info("rotation-check-line-%02d-" + "x" * 40, idx)

    assert log_file.is_file()
    assert (tmp_path / "rotate.log.1").is_file()


def test_setup_logging_without_file_creates_no_file_handler(tmp_path: Path) -> None:
    """校验 file 为空白字符串时仅挂载控制台 handler 且不创建文件。"""
    cfg = LoggingConfig(level="DEBUG", file="   ")
    lg = setup_logging(cfg, logger_name="moyuren")

    assert not any(isinstance(h, logging.FileHandler) for h in lg.handlers)
    assert list(tmp_path.iterdir()) == []
