"""容器构建与部署编排配置的静态契约测试。"""

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_compose_config_includes_runtime_hardening_and_scheduler_envs() -> None:
    """校验 compose.yaml 包含进程回收、共享内存、优雅停机窗口与关键环境变量。"""
    compose_path = REPO_ROOT / "deploy" / "compose.yaml"
    doc: dict[str, Any] = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    service = doc["services"]["moyuren-server"]

    assert service["init"] is True
    assert service["shm_size"] == "256mb"
    assert service["stop_grace_period"] == "35s"

    env = service["environment"]
    assert "MOYUREN_SCHEDULER_MODE" in env
    assert "MOYUREN_SCHEDULER_DAILY_TIMES" in env
    assert "MOYUREN_SCHEDULER_MINUTE_OF_HOUR" in env
    assert "MOYUREN_LOGGING_FILE" in env

    healthcheck_cmd = " ".join(service["healthcheck"]["test"])
    assert "ProxyHandler({})" in healthcheck_cmd
    assert "MOYUREN_SERVER_PORT" in healthcheck_cmd


def test_dockerfile_uses_tini_and_stdout_logging_default() -> None:
    """校验 Dockerfile 使用 tini 引导且默认关闭容器层文件日志。"""
    dockerfile_text = (REPO_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert "tini" in dockerfile_text
    assert 'MOYUREN_LOGGING_FILE=""' in dockerfile_text
    assert 'ENTRYPOINT ["/usr/bin/tini", "--", "/app/docker-entrypoint.sh"]' in dockerfile_text
    assert "ProxyHandler({})" in dockerfile_text
    assert "fonts-noto-color-emoji" in dockerfile_text
