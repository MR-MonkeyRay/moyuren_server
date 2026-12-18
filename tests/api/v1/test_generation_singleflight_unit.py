"""不使用线程化 HTTP 客户端的 API 并发生成单元测试。"""

import asyncio
import json
import logging
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import Response

from app.api.v1.moyuren import get_moyuren
from app.api.v1.ops import ops_generate
from app.core.config import TemplateRenderConfig
from app.core.services import AppServices


@pytest.fixture
def generation_request(tmp_path: Path, mock_services: AppServices) -> Request:
    """创建已配置服务且图片缓存为空的请求。"""
    app = FastAPI()
    config = MagicMock()
    config.paths.cache_dir = str(tmp_path)
    config.ops.api_key = "test-secret-key"
    config.server.base_domain = "http://localhost:8000"
    config.get_templates_config.return_value.items = [SimpleNamespace(name="moyuren")]
    config.get_templates_config.return_value.config = TemplateRenderConfig()
    app.state.config = config
    app.state.logger = logging.getLogger("test.generation")
    app.state.services = mock_services
    (tmp_path / "images").mkdir()
    (tmp_path / "data").mkdir()
    return Request({
        "type": "http",
        "app": app,
        "headers": [(b"authorization", b"Bearer test-secret-key")],
    })


async def _generate_response(request: Request, endpoint: str) -> Response:
    """使用明确的查询参数默认值调用所选生成端点。"""
    if endpoint == "ops":
        return await ops_generate(request)
    with patch("app.api.v1.moyuren.image_width", return_value=1000):
        return await get_moyuren(
            request, date=None, encode="json", template="moyuren", detail=False,
            format=None, width=None,
        )


@pytest.mark.parametrize("endpoint", ["moyuren", "ops"])
async def test_concurrent_generation_returns_success(
    generation_request: Request, endpoint: str
) -> None:
    """并发 API 请求等待同一次生成（single-flight），均返回 200。"""
    app = generation_request.app
    services: AppServices = app.state.services
    cache_dir = Path(app.state.config.paths.cache_dir)
    started = asyncio.Event()
    release = asyncio.Event()

    async def generate(
        _app: FastAPI, template_name: str | None = None, trigger: str = "manual"
    ) -> dict[str, str]:
        started.set()
        await release.wait()
        filename = "moyuren_20260210.jpg"
        (cache_dir / "images" / filename).write_bytes(b"image")
        (cache_dir / "data" / "2026-02-10.json").write_text(json.dumps({
            "date": "2026-02-10",
            "updated": "2026/02/10 07:22:32",
            "updated_at": 1739145752000,
            "images": {"moyuren": filename},
        }))
        return {"moyuren": filename}

    with (
        patch.object(services.generator, "_generate_and_save_image", side_effect=generate) as pipeline,
        patch("app.api.v1.moyuren.today_business", return_value=date(2026, 2, 10)),
        patch("app.api.v1.ops.today_business", return_value=date(2026, 2, 10)),
    ):
        async with asyncio.timeout(1):
            first = asyncio.create_task(_generate_response(generation_request, endpoint))
            await started.wait()
            second = asyncio.create_task(_generate_response(generation_request, endpoint))
            await asyncio.sleep(0)
            assert not second.done()
            release.set()
            responses = await asyncio.gather(first, second)

    assert [response.status_code for response in responses] == [200, 200]
    assert responses[0].body == responses[1].body
    pipeline.assert_awaited_once()


@pytest.mark.parametrize(("endpoint", "retry_after"), [("moyuren", "5"), ("ops", "10")])
async def test_generation_wait_timeout_keeps_busy_response(
    generation_request: Request, endpoint: str, retry_after: str
) -> None:
    """进程内等待超时保留各端点的 503 和 Retry-After 响应。"""
    services: AppServices = generation_request.app.state.services
    started = asyncio.Event()
    release = asyncio.Event()

    async def generate(
        _app: FastAPI, template_name: str | None = None, trigger: str = "manual"
    ) -> dict[str, str]:
        started.set()
        await release.wait()
        return {"moyuren": "moyuren.jpg"}

    with (
        patch.object(services.generator, "_generate_and_save_image", side_effect=generate),
        patch("app.services.generator.INFLIGHT_WAIT_TIMEOUT_SEC", 0.01),
        patch("app.api.v1.moyuren.today_business", return_value=date(2026, 2, 10)),
    ):
        async with asyncio.timeout(1):
            first = asyncio.create_task(services.generator.generate(generation_request.app))
            await started.wait()
            try:
                response = await _generate_response(generation_request, endpoint)
            finally:
                release.set()
                await first

    assert response.status_code == 503
    assert response.headers["Retry-After"] == retry_after
    assert json.loads(bytes(response.body))["error"]["code"] == "GENERATION_5002"


async def test_on_demand_cooldown_returns_503_while_ops_bypasses_and_clears(
    generation_request: Request,
) -> None:
    """按需失败后冷却期内直接返回 503 与 Retry-After，ops 手动触发不受限且成功后清除冷却。"""
    from app.core.errors import StorageError

    app = generation_request.app
    services: AppServices = app.state.services
    cache_dir = Path(app.state.config.paths.cache_dir)
    app.state.config.get_templates_config.return_value.config = TemplateRenderConfig(
        generation_failure_cooldown_sec=30
    )
    now = [1000.0]
    should_fail = [True]

    async def run(
        _app: FastAPI, template_name: str | None = None, trigger: str = "manual"
    ) -> dict[str, str]:
        if should_fail[0]:
            raise StorageError("boom")
        filename = "moyuren_20260210.jpg"
        (cache_dir / "images" / filename).write_bytes(b"image")
        (cache_dir / "data" / "2026-02-10.json").write_text(json.dumps({
            "date": "2026-02-10",
            "updated": "2026/02/10 07:22:32",
            "updated_at": 1739145752000,
            "images": {"moyuren": filename},
        }))
        return {"moyuren": filename}

    with (
        patch("app.services.generator.time.monotonic", side_effect=lambda: now[0]),
        patch("app.api.v1.moyuren.today_business", return_value=date(2026, 2, 10)),
        patch("app.api.v1.ops.today_business", return_value=date(2026, 2, 10)),
        patch.object(
            services.generator,
            "_generate_and_save_image",
            side_effect=run,
        ) as pipeline,
    ):
        first = await _generate_response(generation_request, "moyuren")
        assert first.status_code == 500
        assert pipeline.await_count == 1

        now[0] = 1012.3
        cooled = await _generate_response(generation_request, "moyuren")
        assert cooled.status_code == 503
        assert cooled.headers["Retry-After"] == "18"
        cooled_err = json.loads(bytes(cooled.body))["error"]
        assert cooled_err["code"] == "GENERATION_5002"
        assert "failed" in cooled_err["message"].lower()
        assert pipeline.await_count == 1

        should_fail[0] = False
        ops_resp = await _generate_response(generation_request, "ops")
        assert ops_resp.status_code == 200
        assert pipeline.await_count == 2

        # ops 成功后冷却被清除，删图后按需请求可立即重新触发而不被 503 拦截
        (cache_dir / "images" / "moyuren_20260210.jpg").unlink()
        recovered = await _generate_response(generation_request, "moyuren")
        assert recovered.status_code == 200
        assert pipeline.await_count == 3
