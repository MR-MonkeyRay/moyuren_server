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
    assert 'ENTRYPOINT ["/usr/bin/tini", "-s", "--", "/app/docker-entrypoint.sh"]' in dockerfile_text
    assert "ProxyHandler({})" in dockerfile_text
    assert "fonts-noto-color-emoji" in dockerfile_text
    assert "libatomic1" in dockerfile_text
    assert "python:3.12-slim-bookworm" in dockerfile_text


def test_github_workflows_are_valid_yaml_and_pin_node24_shas() -> None:
    """校验所有 GitHub Actions 工作流 YAML 合法且全部使用 40 位 SHA 固定版本。"""
    import re

    workflows_dir = REPO_ROOT / ".github" / "workflows"
    workflow_files = sorted(workflows_dir.glob("*.yml"))
    assert len(workflow_files) == 4
    uses_pattern = re.compile(r"^\s*-?\s*uses:\s*([^#\s]+)", re.MULTILINE)
    sha_ref_pattern = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+@[0-9a-f]{40}$")
    for wf in workflow_files:
        raw = wf.read_text(encoding="utf-8")
        doc = yaml.safe_load(raw)
        assert isinstance(doc, dict) and "jobs" in doc
        for match in uses_pattern.finditer(raw):
            target = match.group(1)
            if target.startswith("./"):
                continue
            assert sha_ref_pattern.fullmatch(target), f"{wf.name} unpinned action: {target}"
    ci_raw = (workflows_dir / "ci.yml").read_text(encoding="utf-8")
    assert "gitleaks/gitleaks-action" not in ci_raw
    assert "sha256sum -c -" in ci_raw
    ci_doc = yaml.safe_load(ci_raw)
    assert ci_doc["name"] == "CI Pipeline"


def test_dockerignore_and_agents_readme_anchors_are_consistent() -> None:
    """根目录 .dockerignore 排除测试与缓存，且 AGENTS.md 引用的 README 锚点真实存在。"""
    repo_root = Path(__file__).resolve().parents[2]
    dockerignore = (repo_root / ".dockerignore").read_text(encoding="utf-8")
    for pattern in (".git", ".github", "tests/", "cache/", "logs/"):
        assert pattern in dockerignore

    agents_md = (repo_root / "AGENTS.md").read_text(encoding="utf-8")
    readme_md = (repo_root / "README.md").read_text(encoding="utf-8")
    assert "README.md#字体许可与重建" in agents_md
    assert "### 字体许可与重建" in readme_md

    from app.models.schemas import MoyurenDetailResponse
    import json

    for example_file in sorted((repo_root / "example").glob("detail_*.json")):
        payload = json.loads(example_file.read_text(encoding="utf-8"))
        validated = MoyurenDetailResponse.model_validate(payload)
        assert validated.daily_english is not None
        assert "payday" in payload
