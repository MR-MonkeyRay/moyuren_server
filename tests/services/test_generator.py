import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, time, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Coroutine, cast
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time

from app.core.errors import GenerationCooldownError, StorageError
from app.core.filelock import FileLockTimeout
from app.core.services import AppServices
from app.services.compute import DataComputer
from app.services.generator import (
    GenerationBusyError,
    ImageGenerator,
    _read_latest_filename,
    generate_and_save_image,
)
from app.services.renderer import ImageRenderer


def _build_services(generator: ImageGenerator | None = None, **overrides: object) -> AppServices:
    """使用轻量测试替身构建 AppServices 容器。"""
    values: dict[str, object] = {
        "data_fetcher": MagicMock(),
        "holiday_service": MagicMock(),
        "fun_content_service": MagicMock(),
        "kfc_service": MagicMock(),
        "stock_index_service": MagicMock(),
        "gold_price_service": MagicMock(),
        "daily_english_service": MagicMock(),
        "image_renderer": MagicMock(),
        "data_computer": MagicMock(),
        "cache_cleaner": MagicMock(),
        "generator": generator or ImageGenerator(),
    }
    values.update(overrides)
    return AppServices(**cast(dict[str, Any], values))


def _build_app(
    config: object,
    services: AppServices | None = None,
    logger: object | None = None,
) -> MagicMock:
    """构建仅暴露标准状态属性的最小应用。"""
    app = MagicMock()
    app.state.config = config
    app.state.logger = logger or MagicMock()
    app.state.services = services or _build_services()
    return app


class TestGenerationBusyError:
    """测试 GenerationBusyError 异常。"""

    def test_is_exception(self) -> None:
        """验证 GenerationBusyError 继承 AppError 并绑定 GENERATION_BUSY 错误码。"""
        from app.core.errors import AppError, ErrorCode

        error = GenerationBusyError("busy")
        assert isinstance(error, AppError)
        assert error.code == ErrorCode.GENERATION_BUSY

    def test_can_be_raised(self) -> None:
        """验证可以抛出 GenerationBusyError。"""
        with pytest.raises(GenerationBusyError):
            raise GenerationBusyError("Generation in progress")


class TestReadLatestFilename:
    """测试 _read_latest_filename 函数。"""

    def test_reads_v1_state(self, tmp_path: Path) -> None:
        """验证从含 images 映射的数据文件中读取文件名。"""
        data_file = tmp_path / "2026-02-04.json"
        data = {
            "images": {"moyuren": "moyuren_20260204.jpg"},
            "date": "2026-02-04",
        }
        data = {"date": "2026-02-04", "updated": "2026/02/04 10:00:00", "updated_at": 1, **data}
        data_file.write_text(json.dumps(data))

        result = _read_latest_filename(data_file)

        assert result == "moyuren_20260204.jpg"

    def test_reads_v2_state(self, tmp_path: Path) -> None:
        """验证从含多个模板的数据文件中读取文件名。"""
        data_file = tmp_path / "2026-02-04.json"
        data = {
            "images": {
                "moyuren": "moyuren_20260204.jpg",
            },
            "date": "2026-02-04",
        }
        data = {"date": "2026-02-04", "updated": "2026/02/04 10:00:00", "updated_at": 1, **data}
        data_file.write_text(json.dumps(data))

        result = _read_latest_filename(data_file)

        assert result == "moyuren_20260204.jpg"

    def test_reads_v2_state_with_template_name(self, tmp_path: Path) -> None:
        """验证按指定模板名从数据文件中读取文件名。"""
        data_file = tmp_path / "2026-02-04.json"
        data = {
            "images": {
                "moyuren": "moyuren_20260204.jpg",
                "custom": "custom_20260204.jpg",
            },
        }
        data = {"date": "2026-02-04", "updated": "2026/02/04 10:00:00", "updated_at": 1, **data}
        data_file.write_text(json.dumps(data))

        result = _read_latest_filename(data_file, template_name="custom")

        assert result == "custom_20260204.jpg"

    def test_returns_none_for_missing_file(self, tmp_path: Path) -> None:
        """验证文件缺失时返回 None。"""
        data_file = tmp_path / "nonexistent.json"

        result = _read_latest_filename(data_file)

        assert result is None

    def test_returns_none_for_invalid_json(self, tmp_path: Path) -> None:
        """验证 JSON 无效时返回 None。"""
        data_file = tmp_path / "latest.json"
        data_file.write_text("not valid json")

        result = _read_latest_filename(data_file)

        assert result is None

    def test_returns_none_for_non_dict(self, tmp_path: Path) -> None:
        """验证 JSON 不是字典时返回 None。"""
        data_file = tmp_path / "latest.json"
        data_file.write_text(json.dumps(["array", "not", "dict"]))

        result = _read_latest_filename(data_file)

        assert result is None

    def test_returns_none_for_missing_template(self, tmp_path: Path) -> None:
        """验证 images 映射中缺少模板时返回 None。"""
        data_file = tmp_path / "2026-02-04.json"
        data = {
            "images": {
                "moyuren": "moyuren_20260204.jpg",
            },
        }
        data = {"date": "2026-02-04", "updated": "2026/02/04 10:00:00", "updated_at": 1, **data}
        data_file.write_text(json.dumps(data))

        result = _read_latest_filename(data_file, template_name="nonexistent")

        assert result is None

    def test_handles_missing_images_key(self, tmp_path: Path) -> None:
        """验证能够妥善处理缺少 images 键的情况。"""
        data_file = tmp_path / "2026-02-04.json"
        data = {
            "date": "2026-02-04",
        }
        data = {"date": "2026-02-04", "updated": "2026/02/04 10:00:00", "updated_at": 1, **data}
        data_file.write_text(json.dumps(data))

        result = _read_latest_filename(data_file)

        assert result is None


class TestGenerationBusyErrorExceptionChain:
    """测试 generate_and_save_image 的异常链。"""

    @staticmethod
    def _build_app(tmp_path: Path) -> MagicMock:
        """为 generate_and_save_image 构建最小 FastAPI mock 应用。"""
        data_file = tmp_path / "cache" / "latest.json"
        data_file.parent.mkdir(parents=True, exist_ok=True)

        template_item = MagicMock()
        template_item.name = "moyuren"
        templates_config = MagicMock()
        templates_config.get_template.return_value = template_item
        templates_config.items = [template_item]

        config = MagicMock()
        config.paths.cache_dir = str(tmp_path / "cache")
        config.paths.data_file = str(data_file)
        config.get_templates_config.return_value = templates_config
        return _build_app(config)

    @pytest.mark.asyncio
    async def test_busy_error_preserves_inflight_timeout_cause(self, tmp_path: Path) -> None:
        """验证进程内等待超时时保留 TimeoutError 作为异常原因。"""
        app = self._build_app(tmp_path)
        generator = app.state.services.generator
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_generation(*args: object, **kwargs: object) -> dict[str, str]:
            started.set()
            await release.wait()
            return {"moyuren": "moyuren.jpg"}

        with (
            patch.object(generator, "_generate_and_save_image", side_effect=slow_generation),
            patch("app.services.generator.INFLIGHT_WAIT_TIMEOUT_SEC", 0.01),
            pytest.raises(GenerationBusyError) as exc_info,
        ):
            first = asyncio.create_task(generate_and_save_image(app, "moyuren"))
            await started.wait()
            try:
                await generate_and_save_image(app, "moyuren")
            finally:
                release.set()
                await first

        assert isinstance(exc_info.value.__cause__, asyncio.TimeoutError)

    @pytest.mark.asyncio
    async def test_busy_error_preserves_filelock_timeout_cause(self, tmp_path: Path) -> None:
        """验证 generate_and_save_image 将 FileLockTimeout 保留为 __cause__。"""
        app = self._build_app(tmp_path)

        @asynccontextmanager
        async def _raise_timeout(
            *args: object, **kwargs: object
        ) -> AsyncIterator[None]:
            raise FileLockTimeout("lock")
            yield

        with (
            patch(
                "app.services.generator.async_file_lock",
                new=_raise_timeout,
            ),
            pytest.raises(GenerationBusyError) as exc_info,
        ):
            await generate_and_save_image(app)

        assert isinstance(exc_info.value.__cause__, FileLockTimeout)


class TestImageGeneratorSingleFlight:
    """测试进程内合并并发生成请求。"""

    @staticmethod
    def _build_app(generator: ImageGenerator, names: tuple[str, ...] = ("moyuren", "cute")) -> MagicMock:
        templates_config = MagicMock()
        templates_config.items = [SimpleNamespace(name=name) for name in names]
        config = MagicMock()
        config.get_templates_config.return_value = templates_config
        return _build_app(config, _build_services(generator=generator))

    @pytest.mark.asyncio
    async def test_matching_calls_share_one_generation(self) -> None:
        """匹配的调用方共享一次获取和渲染流水线及其结果。"""
        generator = ImageGenerator()
        app = self._build_app(generator)
        started = asyncio.Event()
        release = asyncio.Event()
        fetch = AsyncMock(return_value={"headline": "ok"})
        render = AsyncMock(return_value="moyuren.jpg")

        async def run(*args: object, **kwargs: object) -> dict[str, str]:
            started.set()
            await release.wait()
            await fetch()
            return {"moyuren": await render()}

        with patch.object(generator, "_generate_and_save_image", side_effect=run) as generate:
            first = asyncio.create_task(generator.generate(app, "moyuren"))
            await started.wait()
            second = asyncio.create_task(generator.generate(app, "moyuren"))
            await asyncio.sleep(0)
            release.set()
            first_result, second_result = await asyncio.gather(first, second)

        assert first_result is second_result
        assert first_result == {"moyuren": "moyuren.jpg"}
        generate.assert_awaited_once_with(app, "moyuren", "manual")
        fetch.assert_awaited_once()
        render.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_all_template_call_covers_named_waiter(self) -> None:
        """指定模板的调用共享涵盖该模板的全模板生成任务。"""
        generator = ImageGenerator()
        app = self._build_app(generator)
        started = asyncio.Event()
        release = asyncio.Event()

        async def run(*args: object, **kwargs: object) -> dict[str, str]:
            started.set()
            await release.wait()
            return {"moyuren": "moyuren.jpg", "cute": "cute.jpg"}

        with patch.object(generator, "_generate_and_save_image", side_effect=run) as generate:
            first = asyncio.create_task(generator.generate(app))
            await started.wait()
            second = asyncio.create_task(generator.generate(app, "cute"))
            release.set()
            first_result, second_result = await asyncio.gather(first, second)

        assert first_result is second_result
        generate.assert_awaited_once_with(app, None, "manual")

    @pytest.mark.asyncio
    async def test_exception_propagates_to_all_waiters(self) -> None:
        """创建者及所有匹配的等待方均收到任务异常。"""
        generator = ImageGenerator()
        app = self._build_app(generator)
        started = asyncio.Event()
        release = asyncio.Event()
        failure = StorageError("generation failed")

        async def run(*args: object, **kwargs: object) -> dict[str, str]:
            started.set()
            await release.wait()
            raise failure

        with patch.object(generator, "_generate_and_save_image", side_effect=run) as generate:
            first = asyncio.create_task(generator.generate(app, "moyuren"))
            await started.wait()
            second = asyncio.create_task(generator.generate(app, "moyuren"))
            release.set()
            results = await asyncio.gather(first, second, return_exceptions=True)

        assert results == [failure, failure]
        generate.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_task_timeout_error_propagates_unchanged(self) -> None:
        """生成时抛出的 TimeoutError 原样传递给所有调用方。"""
        generator = ImageGenerator()
        app = self._build_app(generator)
        started = asyncio.Event()
        release = asyncio.Event()
        failure = TimeoutError("upstream timed out")

        async def run(*args: object, **kwargs: object) -> dict[str, str]:
            started.set()
            await release.wait()
            raise failure

        with patch.object(generator, "_generate_and_save_image", side_effect=run):
            creator = asyncio.create_task(generator.generate(app, "moyuren"))
            await started.wait()
            waiter = asyncio.create_task(generator.generate(app, "moyuren"))
            release.set()
            results = await asyncio.gather(creator, waiter, return_exceptions=True)

        assert results == [failure, failure]

    @pytest.mark.asyncio
    async def test_all_template_call_waits_for_partial_named_generation(self) -> None:
        """在途单模板未覆盖全部配置模板时，全模板调用等待其结束后再发起全量生成。"""
        generator = ImageGenerator()
        app = self._build_app(generator, names=("moyuren", "cute"))
        started = asyncio.Event()
        release = asyncio.Event()
        calls: list[str | None] = []

        async def run(
            _app: object, template_name: str | None, _trigger: str
        ) -> dict[str, str]:
            calls.append(template_name)
            if template_name == "moyuren":
                started.set()
                await release.wait()
                return {"moyuren": "moyuren.jpg"}
            return {"moyuren": "moyuren_full.jpg", "cute": "cute_full.jpg"}

        with patch.object(generator, "_generate_and_save_image", side_effect=run):
            creator = asyncio.create_task(generator.generate(app, "moyuren"))
            await started.wait()
            waiter = asyncio.create_task(generator.generate(app))
            await asyncio.sleep(0)
            assert calls == ["moyuren"]
            release.set()
            creator_result, waiter_result = await asyncio.gather(creator, waiter)

        assert calls == ["moyuren", None]
        assert creator_result == {"moyuren": "moyuren.jpg"}
        assert waiter_result == {"moyuren": "moyuren_full.jpg", "cute": "cute_full.jpg"}

    @pytest.mark.asyncio
    async def test_all_template_call_joins_named_generation_when_all_covered(self) -> None:
        """仅配置单个模板时，在途单模板任务已覆盖全部配置，全模板调用可直接复用。"""
        generator = ImageGenerator()
        app = self._build_app(generator, names=("moyuren",))
        started = asyncio.Event()
        release = asyncio.Event()

        async def run(*args: object, **kwargs: object) -> dict[str, str]:
            started.set()
            await release.wait()
            return {"moyuren": "moyuren.jpg"}

        with patch.object(generator, "_generate_and_save_image", side_effect=run) as generate:
            creator = asyncio.create_task(generator.generate(app, "moyuren"))
            await started.wait()
            waiter = asyncio.create_task(generator.generate(app))
            release.set()
            creator_result, waiter_result = await asyncio.gather(creator, waiter)

        assert creator_result is waiter_result
        generate.assert_awaited_once_with(app, "moyuren", "manual")

    @pytest.mark.parametrize(
        "failure",
        [StorageError("single failed"), TimeoutError("upstream timeout")],
    )
    @pytest.mark.asyncio
    async def test_uncovered_all_template_runs_after_named_failure(
        self, failure: Exception
    ) -> None:
        """在途单模板抛出普通异常或内部超时时，已覆盖等待方收到异常，未覆盖全量方继续发起全量生成。"""
        generator = ImageGenerator()
        app = self._build_app(generator, names=("moyuren", "cute"))
        started = asyncio.Event()
        release = asyncio.Event()
        calls: list[str | None] = []

        async def run(
            _app: object, template_name: str | None, _trigger: str
        ) -> dict[str, str]:
            calls.append(template_name)
            if template_name == "moyuren":
                started.set()
                await release.wait()
                raise failure
            return {"moyuren": "moyuren_ok.jpg", "cute": "cute_ok.jpg"}

        with patch.object(generator, "_generate_and_save_image", side_effect=run):
            creator = asyncio.create_task(generator.generate(app, "moyuren"))
            await started.wait()
            covered_waiter = asyncio.create_task(generator.generate(app, "moyuren"))
            full_waiter = asyncio.create_task(generator.generate(app))
            await asyncio.sleep(0)
            release.set()
            creator_res, covered_res, full_res = await asyncio.gather(
                creator, covered_waiter, full_waiter, return_exceptions=True
            )

        assert creator_res is failure
        assert covered_res is failure
        assert full_res == {"moyuren": "moyuren_ok.jpg", "cute": "cute_ok.jpg"}
        assert calls == ["moyuren", None]

    @pytest.mark.parametrize("named_fails", [False, True])
    @pytest.mark.asyncio
    async def test_multiple_queued_all_template_calls_coalesce(
        self, named_fails: bool
    ) -> None:
        """在途单模板任务结束后（无论成功或失败），多个排队的全模板请求合并为一次全量生成。"""
        generator = ImageGenerator()
        app = self._build_app(generator, names=("moyuren", "cute"))
        started = asyncio.Event()
        release = asyncio.Event()
        calls: list[str | None] = []

        async def run(
            _app: object, template_name: str | None, _trigger: str
        ) -> dict[str, str]:
            calls.append(template_name)
            if template_name == "moyuren":
                started.set()
                await release.wait()
                if named_fails:
                    raise StorageError("named failed")
                return {"moyuren": "moyuren.jpg"}
            await asyncio.sleep(0)
            return {"moyuren": "moyuren_all.jpg", "cute": "cute_all.jpg"}

        with patch.object(generator, "_generate_and_save_image", side_effect=run):
            creator = asyncio.create_task(generator.generate(app, "moyuren"))
            await started.wait()
            queued_full = [asyncio.create_task(generator.generate(app)) for _ in range(4)]
            await asyncio.sleep(0)
            release.set()
            creator_res, *full_results = await asyncio.gather(
                creator, *queued_full, return_exceptions=True
            )

        assert calls == ["moyuren", None]
        if named_fails:
            assert isinstance(creator_res, StorageError)
        else:
            assert creator_res == {"moyuren": "moyuren.jpg"}
        assert all(result is full_results[0] for result in full_results)
        assert full_results[0] == {"moyuren": "moyuren_all.jpg", "cute": "cute_all.jpg"}

    @pytest.mark.asyncio
    async def test_uncovered_waiter_propagates_cancellation_and_wait_timeout(self) -> None:
        """未覆盖等待方不会吞掉任务取消，且依然遵守 INFLIGHT_WAIT_TIMEOUT_SEC 等待上限。"""
        generator = ImageGenerator()
        app = self._build_app(generator, names=("moyuren", "cute"))
        started = asyncio.Event()

        async def hang(*args: object, **kwargs: object) -> dict[str, str]:
            started.set()
            await asyncio.Event().wait()
            return {}

        with patch.object(generator, "_generate_and_save_image", side_effect=hang):
            creator = asyncio.create_task(generator.generate(app, "moyuren"))
            await started.wait()
            with (
                patch("app.services.generator.INFLIGHT_WAIT_TIMEOUT_SEC", 0.01),
                pytest.raises(GenerationBusyError) as exc_info,
            ):
                await generator.generate(app)
            assert isinstance(exc_info.value.__cause__, TimeoutError)

            uncovered = asyncio.create_task(generator.generate(app))
            await asyncio.sleep(0)
            await generator.shutdown()
            with pytest.raises(asyncio.CancelledError):
                await uncovered
            with pytest.raises(asyncio.CancelledError):
                await creator

    @pytest.mark.asyncio
    async def test_uncovered_template_runs_after_current_generation(self) -> None:
        """未被当前任务涵盖的模板排队，待当前任务结束后开始生成。"""
        generator = ImageGenerator()
        app = self._build_app(generator)
        first_started = asyncio.Event()
        first_release = asyncio.Event()
        calls: list[str | None] = []

        async def run(
            _app: object, template_name: str | None, _trigger: str
        ) -> dict[str, str]:
            calls.append(template_name)
            if template_name == "moyuren":
                first_started.set()
                await first_release.wait()
            return {cast(str, template_name): f"{template_name}.jpg"}

        with patch.object(generator, "_generate_and_save_image", side_effect=run):
            first = asyncio.create_task(generator.generate(app, "moyuren"))
            await first_started.wait()
            second = asyncio.create_task(generator.generate(app, "cute"))
            await asyncio.sleep(0)
            assert calls == ["moyuren"]
            first_release.set()
            first_result, second_result = await asyncio.gather(first, second)

        assert calls == ["moyuren", "cute"]
        assert first_result == {"moyuren": "moyuren.jpg"}
        assert second_result == {"cute": "cute.jpg"}

    @pytest.mark.asyncio
    async def test_queued_same_template_callers_coalesce_after_current(self) -> None:
        """同一未涵盖模板的多个排队调用共享下一次生成任务。"""
        generator = ImageGenerator()
        app = self._build_app(generator)
        first_started = asyncio.Event()
        first_release = asyncio.Event()
        calls: list[str | None] = []

        async def run(
            _app: object, template_name: str | None, _trigger: str
        ) -> dict[str, str]:
            calls.append(template_name)
            if template_name == "moyuren":
                first_started.set()
                await first_release.wait()
            return {cast(str, template_name): f"{template_name}.jpg"}

        with patch.object(generator, "_generate_and_save_image", side_effect=run):
            first = asyncio.create_task(generator.generate(app, "moyuren"))
            await first_started.wait()
            queued = [
                asyncio.create_task(generator.generate(app, "cute"))
                for _ in range(4)
            ]
            await asyncio.sleep(0)
            first_release.set()
            first_result, *queued_results = await asyncio.gather(first, *queued)

        assert calls == ["moyuren", "cute"]
        assert first_result == {"moyuren": "moyuren.jpg"}
        assert all(result is queued_results[0] for result in queued_results)
        assert queued_results[0] == {"cute": "cute.jpg"}

    @pytest.mark.asyncio
    async def test_distinct_queued_templates_remain_serial_and_coalesce(self) -> None:
        """不同的排队模板串行生成，重复调用则合并。"""
        generator = ImageGenerator()
        app = self._build_app(generator, names=("moyuren", "cute", "work"))
        first_started = asyncio.Event()
        first_release = asyncio.Event()
        active = 0
        max_active = 0
        calls: list[str | None] = []

        async def run(
            _app: object, template_name: str | None, _trigger: str
        ) -> dict[str, str]:
            nonlocal active, max_active
            calls.append(template_name)
            active += 1
            max_active = max(max_active, active)
            try:
                if template_name == "moyuren":
                    first_started.set()
                    await first_release.wait()
                else:
                    await asyncio.sleep(0)
                return {cast(str, template_name): f"{template_name}.jpg"}
            finally:
                active -= 1

        with patch.object(generator, "_generate_and_save_image", side_effect=run):
            first = asyncio.create_task(generator.generate(app, "moyuren"))
            await first_started.wait()
            cute_callers = [
                asyncio.create_task(generator.generate(app, "cute"))
                for _ in range(3)
            ]
            work_callers = [
                asyncio.create_task(generator.generate(app, "work"))
                for _ in range(3)
            ]
            first_release.set()
            results = await asyncio.gather(first, *cute_callers, *work_callers)

        assert max_active == 1
        assert calls[0] == "moyuren"
        assert calls.count("cute") == 1
        assert calls.count("work") == 1
        assert all(result is results[1] for result in results[1:4])
        assert all(result is results[4] for result in results[4:])
        assert generator._task is None
        assert generator._templates == frozenset()

    @pytest.mark.asyncio
    async def test_creator_cancellation_does_not_cancel_generation(self) -> None:
        """取消创建者不会中断受保护的共享任务。"""
        generator = ImageGenerator()
        app = self._build_app(generator)
        started = asyncio.Event()
        release = asyncio.Event()

        async def run(*args: object, **kwargs: object) -> dict[str, str]:
            started.set()
            await release.wait()
            return {"moyuren": "moyuren.jpg"}

        with patch.object(generator, "_generate_and_save_image", side_effect=run) as generate:
            creator = asyncio.create_task(generator.generate(app, "moyuren"))
            await started.wait()
            creator.cancel()
            with pytest.raises(asyncio.CancelledError):
                await creator
            waiter = asyncio.create_task(generator.generate(app, "moyuren"))
            release.set()
            assert await waiter == {"moyuren": "moyuren.jpg"}

        generate.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_waiter_cancellation_does_not_cancel_creator(self) -> None:
        """取消等待方不会中断创建者的共享任务。"""
        generator = ImageGenerator()
        app = self._build_app(generator)
        started = asyncio.Event()
        release = asyncio.Event()

        async def run(*args: object, **kwargs: object) -> dict[str, str]:
            started.set()
            await release.wait()
            return {"moyuren": "moyuren.jpg"}

        with patch.object(generator, "_generate_and_save_image", side_effect=run) as generate:
            creator = asyncio.create_task(generator.generate(app, "moyuren"))
            await started.wait()
            waiter = asyncio.create_task(generator.generate(app, "moyuren"))
            await asyncio.sleep(0)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            release.set()
            assert await creator == {"moyuren": "moyuren.jpg"}

        generate.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_instances_have_independent_flights(self) -> None:
        """不同的生成器实例可以并发生成。"""
        first_generator = ImageGenerator()
        second_generator = ImageGenerator()
        first_app = self._build_app(first_generator)
        second_app = self._build_app(second_generator)
        both_started = asyncio.Event()
        started = 0

        async def run(*args: object, **kwargs: object) -> dict[str, str]:
            nonlocal started
            started += 1
            if started == 2:
                both_started.set()
            await both_started.wait()
            return {"moyuren": "moyuren.jpg"}

        with (
            patch.object(first_generator, "_generate_and_save_image", side_effect=run),
            patch.object(second_generator, "_generate_and_save_image", side_effect=run),
        ):
            results = await asyncio.wait_for(
                asyncio.gather(
                    first_generator.generate(first_app, "moyuren"),
                    second_generator.generate(second_app, "moyuren"),
                ),
                timeout=1,
            )

        assert results == [
            {"moyuren": "moyuren.jpg"},
            {"moyuren": "moyuren.jpg"},
        ]

    @pytest.mark.asyncio
    async def test_shutdown_cancels_and_drains_active_task(self) -> None:
        """关闭时取消并等待当前生成任务结束。"""
        generator = ImageGenerator()
        app = self._build_app(generator)
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def run(*args: object, **kwargs: object) -> dict[str, str]:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            return {}

        with patch.object(generator, "_generate_and_save_image", side_effect=run):
            caller = asyncio.create_task(generator.generate(app, "moyuren"))
            await started.wait()
            await generator.shutdown()
            with pytest.raises(asyncio.CancelledError):
                await caller

        assert cancelled.is_set()

    @pytest.mark.asyncio
    async def test_real_pipeline_is_shared_by_overlapping_calls(
        self, tmp_path: Path
    ) -> None:
        """重叠的封装函数调用只执行一次底层流水线。"""
        generator = ImageGenerator()
        cache_dir = tmp_path / "cache"
        template = SimpleNamespace(name="moyuren")
        templates_config = MagicMock()
        templates_config.items = [template]
        templates_config.get_template.return_value = template
        config = MagicMock()
        config.paths.cache_dir = str(cache_dir)
        config.get_templates_config.return_value = templates_config
        data_computer = MagicMock()
        data_computer.compute.return_value = {"date": {}}
        image_renderer = MagicMock()
        image_renderer.render = AsyncMock(return_value="moyuren.jpg")
        services = _build_services(
            generator=generator,
            data_computer=data_computer,
            image_renderer=image_renderer,
        )
        app = _build_app(config, services)
        fetch_started = asyncio.Event()
        fetch_release = asyncio.Event()

        async def fetch(*args: object, **kwargs: object) -> dict[str, str]:
            fetch_started.set()
            await fetch_release.wait()
            return {"headline": "ok"}

        @asynccontextmanager
        async def file_lock(
            *args: object, **kwargs: object
        ) -> AsyncIterator[None]:
            yield

        with (
            patch("app.services.generator.async_file_lock", new=file_lock),
            patch(
                "app.services.generator._fetch_all_data_parallel",
                new=AsyncMock(side_effect=fetch),
            ) as fetch_mock,
            patch("app.services.generator._update_data_file", new=AsyncMock()),
            patch("app.services.generator._schedule_cache_cleanup"),
        ):
            creator = asyncio.create_task(generate_and_save_image(app, "moyuren"))
            await fetch_started.wait()
            waiter = asyncio.create_task(generate_and_save_image(app, "moyuren"))
            fetch_release.set()
            creator_result, waiter_result = await asyncio.gather(creator, waiter)

        assert creator_result is waiter_result
        fetch_mock.assert_awaited_once()
        data_computer.compute.assert_called_once()
        image_renderer.render.assert_awaited_once()


class TestReadDataFile:
    """测试 _read_data_file 函数。"""

    def test_returns_dict_for_valid_json(self, tmp_path: Path) -> None:
        from app.services.generator import _read_data_file

        data_file = tmp_path / "state.json"
        data = {
            "date": "2026-02-04", "updated": "2026/02/04 10:00:00",
            "updated_at": 1, "images": {"moyuren": "image.jpg"}, "key": "value",
        }
        data_file.write_text(json.dumps(data), encoding="utf-8")
        result = _read_data_file(data_file)
        assert result == data

    def test_returns_none_for_non_dict_json(self, tmp_path: Path) -> None:
        from app.services.generator import _read_data_file

        data_file = tmp_path / "state.json"
        data_file.write_text(json.dumps(["not", "dict"]), encoding="utf-8")
        result = _read_data_file(data_file)
        assert result is None

    def test_returns_none_for_invalid_json(self, tmp_path: Path) -> None:
        from app.services.generator import _read_data_file

        data_file = tmp_path / "state.json"
        data_file.write_text("{invalid json", encoding="utf-8")
        result = _read_data_file(data_file)
        assert result is None

    def test_returns_none_on_os_error(self, tmp_path: Path) -> None:
        from app.services.generator import _read_data_file

        data_file = tmp_path / "nonexistent.json"
        result = _read_data_file(data_file)
        assert result is None


class TestIsRecentlyUpdated:
    """测试 _is_recently_updated 函数。"""

    def test_returns_true_when_within_threshold(self) -> None:
        from app.services.generator import _is_recently_updated

        with patch("app.services.generator.time.time", return_value=1000.0):
            result = _is_recently_updated({"updated_at": 995500}, threshold_sec=10)
        assert result is True

    def test_returns_false_when_stale(self) -> None:
        from app.services.generator import _is_recently_updated

        with patch("app.services.generator.time.time", return_value=1000.0):
            result = _is_recently_updated({"updated_at": 980000}, threshold_sec=10)
        assert result is False

    @pytest.mark.parametrize("updated_at", [None, "1000", True, 0, -1])
    def test_returns_false_for_invalid_updated_at(self, updated_at: object) -> None:
        from app.services.generator import _is_recently_updated

        with patch("app.services.generator.time.time", return_value=1000.0):
            result = _is_recently_updated({"updated_at": updated_at})
        assert result is False


class TestFetchAllDataParallel:
    """测试 _fetch_all_data_parallel 函数。"""

    @pytest.mark.asyncio
    async def test_uses_empty_holidays_when_service_is_disabled(self) -> None:
        """节假日服务缺失时使用空节假日列表继续生成。"""
        from app.services.generator import _fetch_all_data_parallel

        services = _build_services(
            data_fetcher=None,
            holiday_service=None,
            fun_content_service=None,
            kfc_service=None,
            stock_index_service=None,
            gold_price_service=None,
            daily_english_service=None,
        )
        app = MagicMock()
        app.state.services = services

        result = await _fetch_all_data_parallel(app, MagicMock())

        assert result == {
            "holidays": [],
            "make_up_workdays": [],
            "fun_content": None,
            "kfc_copy": None,
            "stock_indices": None,
            "gold_price": None,
            "daily_english": None,
            "stale_sources": [],
        }

    @pytest.mark.asyncio
    async def test_fetches_all_data_from_service_container(self) -> None:
        from app.services.generator import _fetch_all_data_parallel

        services = _build_services(
            data_fetcher=SimpleNamespace(get=AsyncMock(return_value={"headline": "ok"})),
            holiday_service=SimpleNamespace(get=AsyncMock(return_value={
                "holidays": [{"name": "春节"}],
                "make_up_workdays": ["2027-02-06"],
            })),
            fun_content_service=SimpleNamespace(get=AsyncMock(return_value={"title": "摸鱼文案"})),
            kfc_service=SimpleNamespace(get=AsyncMock(return_value={"content": "疯狂星期四"})),
            stock_index_service=SimpleNamespace(fetch_indices=AsyncMock(return_value={"items": [1, 2]})),
            gold_price_service=SimpleNamespace(get=AsyncMock(return_value={"today_price": "680.00", "sell_price": "670.00", "unit": "元/克"})),
            daily_english_service=SimpleNamespace(get=AsyncMock(return_value={"word": "hello", "translation": "你好"})),
        )
        app = MagicMock()
        app.state.services = services
        logger = MagicMock()

        result = await _fetch_all_data_parallel(app, logger)

        assert result["headline"] == "ok"
        assert result["holidays"] == [{"name": "春节"}]
        assert result["make_up_workdays"] == ["2027-02-06"]
        assert result["fun_content"] == {"title": "摸鱼文案"}
        assert result["kfc_copy"] == {"content": "疯狂星期四"}
        assert result["stock_indices"] == {"items": [1, 2]}
        assert result["gold_price"] == {"today_price": "680.00", "sell_price": "670.00", "unit": "元/克"}
        assert result["daily_english"] == {"word": "hello", "translation": "你好"}

    @pytest.mark.asyncio
    async def test_handles_missing_optional_services_and_errors(self) -> None:
        from app.services.generator import _fetch_all_data_parallel

        app = MagicMock()
        app.state.services = _build_services(
                data_fetcher=SimpleNamespace(get=AsyncMock(return_value=["bad-data"])),
                holiday_service=SimpleNamespace(get=AsyncMock(side_effect=RuntimeError("down"))),
                fun_content_service=SimpleNamespace(get=AsyncMock(side_effect=RuntimeError("down"))),
                kfc_service=None,
                stock_index_service=None,
                gold_price_service=None,
                daily_english_service=None,
        )
        logger = MagicMock()

        result = await _fetch_all_data_parallel(app, logger)

        assert result == {"holidays": [], "make_up_workdays": [], "fun_content": None, "kfc_copy": None, "stock_indices": None, "gold_price": None, "daily_english": None, "stale_sources": []}
        warning_messages = [call.args[0] for call in logger.warning.call_args_list]
        assert any("raw_data is not dict" in msg for msg in warning_messages)

    @pytest.mark.asyncio
    async def test_handles_none_returns_and_exceptions(self) -> None:
        from app.services.generator import _fetch_all_data_parallel

        services = _build_services(
            data_fetcher=SimpleNamespace(get=AsyncMock(side_effect=RuntimeError("api down"))),
            holiday_service=SimpleNamespace(get=AsyncMock(return_value=None)),
            fun_content_service=SimpleNamespace(get=AsyncMock(return_value=None)),
            kfc_service=SimpleNamespace(get=AsyncMock(side_effect=RuntimeError("kfc down"))),
            stock_index_service=SimpleNamespace(fetch_indices=AsyncMock(side_effect=RuntimeError("stock down"))),
            gold_price_service=SimpleNamespace(get=AsyncMock(side_effect=RuntimeError("gold down"))),
            daily_english_service=SimpleNamespace(get=AsyncMock(side_effect=RuntimeError("english down"))),
        )
        app = MagicMock()
        app.state.services = services
        logger = MagicMock()

        result = await _fetch_all_data_parallel(app, logger)

        assert result == {"holidays": [], "make_up_workdays": [], "fun_content": None, "kfc_copy": None, "stock_indices": None, "gold_price": None, "daily_english": None, "stale_sources": []}



    @pytest.mark.asyncio
    async def test_threads_business_snapshot_across_midnight_to_daily_caches_and_stocks(
        self, tmp_path: Path
    ) -> None:
        """验证跨午夜生成时，KFC、趣味内容与股票指数均统一使用启动时刻的业务快照而非午夜后的系统时钟。"""
        from datetime import date
        from app.core.config import CrazyThursdaySource, FunContentEndpoint, FunContentSource
        from app.services.fun_content import CachedFunContentService
        from app.services.generator import _fetch_all_data_parallel
        from app.services.kfc import CachedKfcService

        logger = logging.getLogger("test.snapshot")
        kfc_service = CachedKfcService(
            CrazyThursdaySource(url="https://api.example.com/kfc", timeout_sec=5),
            logger,
            tmp_path,
        )
        kfc_service._service.fetch_kfc_copy = AsyncMock(return_value="周四快照文案")  # type: ignore[method-assign]

        fun_service = CachedFunContentService(
            FunContentSource(
                timeout_sec=5,
                endpoints=[
                    FunContentEndpoint(
                        name="hitokoto",
                        url="https://api.example.com/hitokoto",
                        data_path="data.hitokoto",
                        display_title="一言",
                    )
                ],
            ),
            logger,
            tmp_path,
        )
        seen_fun_dates: list[date] = []

        async def _fake_fun(d: date) -> dict[str, str]:
            seen_fun_dates.append(d)
            return {"title": "一言", "content": "快照句子", "type": "hitokoto"}

        fun_service._service.fetch_content = _fake_fun  # type: ignore[method-assign]
        stock_mock = SimpleNamespace(fetch_indices=AsyncMock(return_value={"items": []}))

        snapshot = datetime(2026, 2, 5, 23, 59, 59, tzinfo=ZoneInfo("Asia/Shanghai"))
        app = MagicMock()
        app.state.services = _build_services(
            data_fetcher=None,
            holiday_service=None,
            fun_content_service=fun_service,
            kfc_service=kfc_service,
            stock_index_service=stock_mock,
            gold_price_service=None,
            daily_english_service=None,
        )

        with freeze_time("2026-02-06T00:00:05+08:00"):
            result = await _fetch_all_data_parallel(app, logger, now=snapshot)

        assert result["kfc_copy"] == "周四快照文案"
        assert seen_fun_dates == [date(2026, 2, 5)]
        stock_mock.fetch_indices.assert_awaited_once_with(now=snapshot)
        assert json.loads((tmp_path / "kfc.json").read_text(encoding="utf-8"))["date"] == "2026-02-05"
        assert json.loads((tmp_path / "fun_content.json").read_text(encoding="utf-8"))["date"] == "2026-02-05"


class TestScheduleCacheCleanup:
    """测试 _schedule_cache_cleanup 函数。"""

    @pytest.mark.asyncio
    async def test_retains_cleanup_task_until_done(self) -> None:
        """保留未完成清理任务的引用，完成后释放。"""
        import app.services.generator as generator_module

        started = asyncio.Event()
        release = asyncio.Event()

        async def cleanup_inline(*args: object) -> dict[str, int]:
            started.set()
            await release.wait()
            return {"deleted_files": 0, "freed_bytes": 0}

        with patch("app.services.generator.asyncio.to_thread", side_effect=cleanup_inline):
            generator_module._schedule_cache_cleanup(MagicMock(), MagicMock())
            await started.wait()
            try:
                tasks = generator_module._cleanup_tasks.copy()
                assert len(tasks) == 1
                task = next(iter(tasks))
                assert not task.done()
            finally:
                release.set()
                await asyncio.sleep(0)
                await asyncio.sleep(0)

        assert task.done()
        assert task not in generator_module._cleanup_tasks

    @pytest.mark.asyncio
    async def test_schedules_cleanup_and_logs_result(self, caplog: pytest.LogCaptureFixture) -> None:
        from unittest.mock import AsyncMock

        from app.services.generator import _schedule_cache_cleanup

        cache_cleaner = MagicMock()
        logger = logging.getLogger("test.cleanup")
        caplog.set_level(logging.INFO, logger=logger.name)
        created_tasks: list[asyncio.Task[Any]] = []
        original_create_task = asyncio.create_task

        def _capture_task(coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
            task = original_create_task(coro)
            created_tasks.append(task)
            return task

        with (
            patch("app.services.generator.asyncio.create_task", side_effect=_capture_task),
            patch(
                "app.services.generator.asyncio.to_thread",
                new=AsyncMock(return_value={"deleted_files": 2, "freed_bytes": 4096}),
            ),
        ):
            _schedule_cache_cleanup(cache_cleaner, logger)
            await asyncio.gather(*created_tasks)

        assert "Cleaned up 2 expired cache file(s), freed 4.0 KB" in caplog.messages

    @pytest.mark.asyncio
    async def test_logs_warning_when_cleanup_fails(self, caplog: pytest.LogCaptureFixture) -> None:
        from unittest.mock import AsyncMock

        from app.services.generator import _schedule_cache_cleanup

        cache_cleaner = MagicMock()
        logger = logging.getLogger("test.cleanup")
        created_tasks: list[asyncio.Task[Any]] = []
        original_create_task = asyncio.create_task

        def _capture_task(coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
            task = original_create_task(coro)
            created_tasks.append(task)
            return task

        with (
            patch("app.services.generator.asyncio.create_task", side_effect=_capture_task),
            patch("app.services.generator.asyncio.to_thread", new=AsyncMock(side_effect=RuntimeError("boom"))),
        ):
            _schedule_cache_cleanup(cache_cleaner, logger)
            await asyncio.gather(*created_tasks)

        assert "Cache cleanup failed: boom" in caplog.messages


class TestUpdateDataFile:
    """测试 _update_data_file 函数。"""

    @pytest.mark.asyncio
    async def test_writes_data_file_and_merges_existing_images(self, tmp_path: Path) -> None:
        from datetime import date, datetime, timezone

        from app.services.generator import _update_data_file

        async def run_inline(func: Any) -> None:
            func()

        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        business_date = date(2026, 2, 5)
        data_file = data_dir / f"{business_date.isoformat()}.json"
        data_file.write_text(json.dumps({
            "date": business_date.isoformat(), "updated": "2026/02/05 09:00:00",
            "updated_at": 1, "images": {"legacy": "legacy.jpg"},
        }), encoding="utf-8")

        template_data = {
            "date": {"week_cn": "星期四", "lunar_date": "正月初八"},
            "weekend": {"days_left": 2, "is_weekend": False},
            "solar_term": {"name": "立春"},
            "guide": {"yi": ["摸鱼"], "ji": ["加班"]},
            "holidays": [{"name": "春节", "days_left": 10, "color": "#FF0000"}, "invalid"],
            "news_list": [{"text": "新闻1"}, {}, 123],
            "news_meta": {"total": 2},
            "history": {"title": "摸鱼语录", "content": "今天也要开心"},
            "kfc_content": {"content": "疯狂星期四文案", "source": "kfc"},
            "daily_english": {
                "word": "hello",
                "translation": "capped translation",
                "definition": "capped definition",
            },
        }
        raw_data = {
            "stock_indices": {"items": [{"name": "上证指数"}]},
            "daily_english": {
                "word": "hello",
                "translation": "uncapped translation from source",
                "definition": "uncapped definition from source",
            },
        }
        fixed_now = datetime(2026, 2, 5, 9, 30, 0, tzinfo=timezone.utc)

        with (
            patch("app.services.generator.now_business", return_value=fixed_now),
            patch("app.services.generator.get_display_timezone", return_value=timezone.utc),
            patch("app.services.generator.asyncio.to_thread", side_effect=run_inline),
        ):
            await _update_data_file(
                data_dir=str(data_dir),
                filename="moyuren_20260205.jpg",
                template_data=template_data,
                raw_data=raw_data,
                config=MagicMock(),
                template_name="moyuren",
            )

        saved_data = json.loads(data_file.read_text(encoding="utf-8"))
        assert saved_data["images"] == {"legacy": "legacy.jpg", "moyuren": "moyuren_20260205.jpg"}
        assert saved_data["weekday"] == "星期四"
        assert saved_data["holidays"] == [{"name": "春节", "days_left": 10}]
        assert saved_data["fun_content"] == {"type": "moyu_quote", "title": "摸鱼语录", "text": "今天也要开心"}
        assert saved_data["kfc_content"] == "疯狂星期四文案"
        assert saved_data["daily_english"] == template_data["daily_english"]

    @pytest.mark.asyncio
    async def test_raises_storage_error_on_replace_failure(self, tmp_path: Path) -> None:
        from datetime import datetime, timezone

        from app.core.errors import StorageError
        from app.services.generator import _update_data_file

        data_dir = tmp_path / "data"
        fixed_now = datetime(2026, 2, 6, 10, 0, 0, tzinfo=timezone.utc)

        with (
            patch("app.services.generator.now_business", return_value=fixed_now),
            patch("app.services.generator.get_display_timezone", return_value=timezone.utc),
            patch("app.models.schemas.os.replace", side_effect=OSError("disk full")),
        ):
            with pytest.raises(StorageError):
                await _update_data_file(
                    data_dir=str(data_dir),
                    filename="moyuren_20260206.jpg",
                    template_data={"date": {}, "holidays": [], "news_list": []},
                    raw_data={},
                    config=MagicMock(),
                    template_name="moyuren",
                )


class TestGenerateAndSaveImageNormalFlow:
    """测试 generate_and_save_image 的正常生成流程。"""

    @pytest.mark.parametrize(
        ("snapshot_iso", "write_iso", "expected_thursday", "expected_updated"),
        [
            ("2026-02-04T23:59:59+08:00", "2026-02-05T00:00:30+08:00", False, "2026/02/04 16:00:30"),
            ("2026-02-05T23:59:59+08:00", "2026-02-06T00:00:30+08:00", True, "2026/02/05 16:00:30"),
            ("2026-02-05T02:00:00+08:00", "2026-02-05T02:00:30+08:00", True, "2026/02/04 18:00:30"),
        ],
    )
    @pytest.mark.asyncio
    async def test_uses_snapshot_through_render_and_write(
        self,
        tmp_path: Path,
        snapshot_iso: str,
        write_iso: str,
        expected_thursday: bool,
        expected_updated: str,
    ) -> None:
        """保留快照的日期和星期，时间戳则使用实际写入时间。"""
        app = TestGenerationBusyErrorExceptionChain._build_app(tmp_path)
        snapshot = datetime.fromisoformat(snapshot_iso)
        computer = DataComputer()
        app.state.services.data_computer.compute.side_effect = computer.compute
        renderer = ImageRenderer.__new__(ImageRenderer)

        @asynccontextmanager
        async def fake_file_lock(*args: object, **kwargs: object) -> AsyncIterator[None]:
            yield

        with (
            freeze_time(snapshot_iso) as clock,
            patch("app.services.calendar._business_timezone", ZoneInfo("Asia/Shanghai")),
            patch("app.services.generator.get_display_timezone", return_value=timezone.utc),
            patch("app.services.generator.now_business", wraps=lambda: snapshot) as mock_now,
            patch("app.services.generator.async_file_lock", new=fake_file_lock),
            patch("app.services.generator._fetch_all_data_parallel", new=AsyncMock(return_value={})),
            patch("app.services.generator._schedule_cache_cleanup"),
        ):
            async def render(data: dict, template_name: str, *, now: datetime) -> str:
                assert data["date"]["day"] == str(snapshot.day)
                assert data["date"]["week_cn"] == ("星期四" if expected_thursday else "星期三")
                clock.move_to(write_iso)
                return renderer._generate_filename(template_name, now=now)

            app.state.services.image_renderer.render = AsyncMock(side_effect=render)
            results = await generate_and_save_image(app)
            saved_at_write = json.loads(
                (tmp_path / "cache" / "data" / f"{snapshot.date()}.json").read_text()
            )
            from app.services.generator import _is_recently_updated

            assert _is_recently_updated(saved_at_write, threshold_sec=10)

        data_dir = tmp_path / "cache" / "data"
        saved = json.loads((data_dir / f"{snapshot.date()}.json").read_text())
        assert list(data_dir.glob("*.json")) == [data_dir / f"{snapshot.date()}.json"]
        assert saved["date"] == snapshot.date().isoformat()
        assert saved["is_crazy_thursday"] is expected_thursday
        assert saved["updated"] == expected_updated
        assert saved["updated_at"] == int(datetime.fromisoformat(write_iso).timestamp() * 1000)
        assert results == {"moyuren": f"moyuren_{snapshot:%Y%m%d_%H%M%S}.jpg"}
        assert saved["images"] == results
        app.state.services.data_computer.compute.assert_called_once_with({}, now=snapshot)
        mock_now.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_runs_full_pipeline(self, tmp_path: Path) -> None:
        from datetime import date
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        business_date = date(2026, 2, 5)
        data_dir = cache_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        data_file = data_dir / f"{business_date.isoformat()}.json"
        data_file.write_text("{}", encoding="utf-8")

        logger = MagicMock()
        template_item = SimpleNamespace(name="moyuren")
        templates_config = MagicMock()
        templates_config.items = [template_item]

        config = MagicMock()
        config.paths = SimpleNamespace(cache_dir=str(cache_dir))
        config.get_templates_config.return_value = templates_config

        data_computer = MagicMock()
        image_renderer = MagicMock()
        image_renderer.render = AsyncMock(return_value="moyuren_20260205.jpg")
        cache_cleaner = MagicMock()

        app = _build_app(
            config,
            _build_services(
                data_computer=data_computer,
                image_renderer=image_renderer,
                cache_cleaner=cache_cleaner,
            ),
            logger,
        )

        raw_data = {"api_data": "ok"}
        template_data = {"date": {"week_cn": "星期四"}}
        data_computer.compute.return_value = template_data

        @asynccontextmanager
        async def _fake_file_lock(
            *args: object, **kwargs: object
        ) -> AsyncIterator[None]:
            yield

        mock_fetch = AsyncMock(return_value=raw_data)
        mock_update = AsyncMock()

        with (
            patch("app.services.generator.async_file_lock", new=_fake_file_lock),
            patch("app.services.generator.now_business", return_value=datetime.combine(business_date, time(12), tzinfo=timezone.utc)),
            patch("app.services.generator._read_data_file", return_value={"updated_at": 1}),
            patch("app.services.generator._is_recently_updated", return_value=True),
            patch("app.services.generator._read_latest_filename", return_value=None),
            patch("app.services.generator._fetch_all_data_parallel", new=mock_fetch),
            patch("app.services.generator._update_data_file", new=mock_update),
            patch("app.services.generator._schedule_cache_cleanup") as mock_cleanup,
        ):
            results = await generate_and_save_image(app)

        assert results == {"moyuren": "moyuren_20260205.jpg"}
        mock_fetch.assert_awaited_once()
        data_computer.compute.assert_called_once_with(
            raw_data, now=datetime.combine(business_date, time(12), tzinfo=timezone.utc)
        )
        image_renderer.render.assert_awaited_once()
        mock_update.assert_awaited_once()
        mock_cleanup.assert_called_once()

    @pytest.mark.asyncio
    async def test_skips_generation_when_recently_updated(self, tmp_path: Path) -> None:
        from datetime import date
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        business_date = date(2026, 2, 5)
        data_dir = cache_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        data_file = data_dir / f"{business_date.isoformat()}.json"
        data_file.write_text("{}", encoding="utf-8")
        images_dir = cache_dir / "images"
        images_dir.mkdir(parents=True, exist_ok=True)
        (images_dir / "moyuren_cached.jpg").write_bytes(b"cached")

        logger = MagicMock()
        template_item = SimpleNamespace(name="moyuren")
        templates_config = MagicMock()
        templates_config.items = [template_item]

        config = MagicMock()
        config.paths = SimpleNamespace(cache_dir=str(cache_dir))
        config.get_templates_config.return_value = templates_config

        app = _build_app(config, logger=logger)

        @asynccontextmanager
        async def _fake_file_lock(
            *args: object, **kwargs: object
        ) -> AsyncIterator[None]:
            yield

        with (
            patch("app.services.generator.async_file_lock", new=_fake_file_lock),
            patch("app.services.generator.now_business", return_value=datetime.combine(business_date, time(12), tzinfo=timezone.utc)),
            patch("app.services.generator._read_data_file", return_value={"updated_at": 999}),
            patch("app.services.generator._is_recently_updated", return_value=True),
            patch("app.services.generator._read_latest_filename", return_value="moyuren_cached.jpg"),
        ):
            results = await generate_and_save_image(app)

        assert results == {"moyuren": "moyuren_cached.jpg"}

    @pytest.mark.asyncio
    async def test_rerenders_recent_template_when_cached_image_is_missing(
        self, tmp_path: Path
    ) -> None:
        """近期生成模板引用的图片缺失时重新渲染。"""
        from datetime import date
        cache_dir = tmp_path / "cache"
        data_dir = cache_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        business_date = date(2026, 2, 5)
        data_file = data_dir / f"{business_date.isoformat()}.json"
        data_file.write_text("{}", encoding="utf-8")

        logger = MagicMock()
        template_item = SimpleNamespace(name="moyuren")
        templates_config = MagicMock()
        templates_config.items = [template_item]

        config = MagicMock()
        config.paths = SimpleNamespace(cache_dir=str(cache_dir))
        config.get_templates_config.return_value = templates_config

        data_computer = MagicMock()
        data_computer.compute.return_value = {"date": {"week_cn": "星期四"}}
        image_renderer = MagicMock()
        image_renderer.render = AsyncMock(return_value="moyuren_new.jpg")
        app = _build_app(
            config,
            _build_services(
                data_computer=data_computer,
                image_renderer=image_renderer,
                cache_cleaner=MagicMock(),
            ),
            logger,
        )

        @asynccontextmanager
        async def _fake_file_lock(*args: object, **kwargs: object) -> AsyncIterator[None]:
            yield

        with (
            patch("app.services.generator.async_file_lock", new=_fake_file_lock),
            patch(
                "app.services.generator.now_business",
                return_value=datetime.combine(
                    business_date, time(12), tzinfo=timezone.utc
                ),
            ),
            patch(
                "app.services.generator._read_data_file",
                return_value={"updated_at": 999},
            ),
            patch("app.services.generator._is_recently_updated", return_value=True),
            patch(
                "app.services.generator._read_latest_filename",
                return_value="moyuren_missing.jpg",
            ),
            patch(
                "app.services.generator._fetch_all_data_parallel",
                new=AsyncMock(return_value={}),
            ),
            patch("app.services.generator._update_data_file", new=AsyncMock()),
            patch("app.services.generator._schedule_cache_cleanup"),
        ):
            results = await generate_and_save_image(app)

        assert results == {"moyuren": "moyuren_new.jpg"}
        image_renderer.render.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_partial_template_failure(self, tmp_path: Path) -> None:
        """验证部分模板失败时只返回成功结果。"""
        from datetime import date

        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        business_date = date(2026, 2, 5)
        data_dir = cache_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        data_file = data_dir / f"{business_date.isoformat()}.json"
        data_file.write_text("{}", encoding="utf-8")

        logger = MagicMock()
        template_a = SimpleNamespace(name="moyuren")
        template_b = SimpleNamespace(name="moyuren_cute")
        templates_config = MagicMock()
        templates_config.items = [template_a, template_b]

        config = MagicMock()
        config.paths = SimpleNamespace(cache_dir=str(cache_dir))
        config.get_templates_config.return_value = templates_config

        data_computer = MagicMock()
        image_renderer = MagicMock()
        # 第一个模板成功，第二个失败
        image_renderer.render = AsyncMock(
            side_effect=["moyuren_20260205.jpg", Exception("render error")]
        )
        cache_cleaner = MagicMock()

        app = _build_app(
            config,
            _build_services(
                data_computer=data_computer,
                image_renderer=image_renderer,
                cache_cleaner=cache_cleaner,
            ),
            logger,
        )

        raw_data = {"api_data": "ok"}
        data_computer.compute.return_value = {"date": {"week_cn": "星期四"}}

        @asynccontextmanager
        async def _fake_file_lock(
            *args: object, **kwargs: object
        ) -> AsyncIterator[None]:
            yield

        mock_fetch = AsyncMock(return_value=raw_data)
        mock_update = AsyncMock()

        with (
            patch("app.services.generator.async_file_lock", new=_fake_file_lock),
            patch("app.services.generator.now_business", return_value=datetime.combine(business_date, time(12), tzinfo=timezone.utc)),
            patch("app.services.generator._read_data_file", return_value={"updated_at": 1}),
            patch("app.services.generator._is_recently_updated", return_value=True),
            patch("app.services.generator._read_latest_filename", return_value=None),
            patch("app.services.generator._fetch_all_data_parallel", new=mock_fetch),
            patch("app.services.generator._update_data_file", new=mock_update),
            patch("app.services.generator._schedule_cache_cleanup"),
        ):
            results = await generate_and_save_image(app)

        # 结果中应仅包含成功的模板
        assert results == {"moyuren": "moyuren_20260205.jpg"}
        assert "moyuren_cute" not in results

    @pytest.mark.asyncio
    async def test_all_templates_fail_raises_storage_error(self, tmp_path: Path) -> None:
        """验证所有模板均失败时抛出 StorageError。"""
        from datetime import date

        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        business_date = date(2026, 2, 5)
        data_dir = cache_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        data_file = data_dir / f"{business_date.isoformat()}.json"
        data_file.write_text("{}", encoding="utf-8")

        logger = MagicMock()
        template_a = SimpleNamespace(name="moyuren")
        template_b = SimpleNamespace(name="moyuren_cute")
        templates_config = MagicMock()
        templates_config.items = [template_a, template_b]

        config = MagicMock()
        config.paths = SimpleNamespace(cache_dir=str(cache_dir))
        config.get_templates_config.return_value = templates_config

        data_computer = MagicMock()
        image_renderer = MagicMock()
        # 两个模板均失败
        image_renderer.render = AsyncMock(side_effect=Exception("render error"))
        cache_cleaner = MagicMock()

        app = _build_app(
            config,
            _build_services(
                data_computer=data_computer,
                image_renderer=image_renderer,
                cache_cleaner=cache_cleaner,
            ),
            logger,
        )

        data_computer.compute.return_value = {"date": {"week_cn": "星期四"}}

        @asynccontextmanager
        async def _fake_file_lock(
            *args: object, **kwargs: object
        ) -> AsyncIterator[None]:
            yield

        mock_fetch = AsyncMock(return_value={"api_data": "ok"})

        with (
            patch("app.services.generator.async_file_lock", new=_fake_file_lock),
            patch("app.services.generator.now_business", return_value=datetime.combine(business_date, time(12), tzinfo=timezone.utc)),
            patch("app.services.generator._read_data_file", return_value={"updated_at": 1}),
            patch("app.services.generator._is_recently_updated", return_value=True),
            patch("app.services.generator._read_latest_filename", return_value=None),
            patch("app.services.generator._fetch_all_data_parallel", new=mock_fetch),
            patch("app.services.generator._update_data_file", new=AsyncMock()),
            patch("app.services.generator._schedule_cache_cleanup"),
        ):
            with pytest.raises(StorageError, match="All templates failed to render"):
                await generate_and_save_image(app)

    @pytest.mark.asyncio
    async def test_partial_cache_renders_missing_only(self, tmp_path: Path) -> None:
        """验证复用已缓存模板，仅渲染缺失模板。"""
        from datetime import date

        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        business_date = date(2026, 2, 5)
        data_dir = cache_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        data_file = data_dir / f"{business_date.isoformat()}.json"
        data_file.write_text("{}", encoding="utf-8")
        images_dir = cache_dir / "images"
        images_dir.mkdir(parents=True, exist_ok=True)
        (images_dir / "moyuren_cached.jpg").write_bytes(b"cached")

        logger = MagicMock()
        template_a = SimpleNamespace(name="moyuren")
        template_b = SimpleNamespace(name="moyuren_cute")
        templates_config = MagicMock()
        templates_config.items = [template_a, template_b]

        config = MagicMock()
        config.paths = SimpleNamespace(cache_dir=str(cache_dir))
        config.get_templates_config.return_value = templates_config

        data_computer = MagicMock()
        image_renderer = MagicMock()
        # 仅渲染缺失的模板（moyuren_cute）
        image_renderer.render = AsyncMock(return_value="cute_20260205.jpg")
        cache_cleaner = MagicMock()

        app = _build_app(
            config,
            _build_services(
                data_computer=data_computer,
                image_renderer=image_renderer,
                cache_cleaner=cache_cleaner,
            ),
            logger,
        )

        data_computer.compute.return_value = {"date": {"week_cn": "星期四"}}

        @asynccontextmanager
        async def _fake_file_lock(
            *args: object, **kwargs: object
        ) -> AsyncIterator[None]:
            yield

        mock_fetch = AsyncMock(return_value={"api_data": "ok"})
        mock_update = AsyncMock()

        # _read_latest_filename 对 moyuren 返回缓存文件，对 moyuren_cute 返回 None
        def fake_read_latest(_data_file_path: Path, tname: str) -> str | None:
            if tname == "moyuren":
                return "moyuren_cached.jpg"
            return None

        with (
            patch("app.services.generator.async_file_lock", new=_fake_file_lock),
            patch("app.services.generator.now_business", return_value=datetime.combine(business_date, time(12), tzinfo=timezone.utc)),
            patch("app.services.generator._read_data_file", return_value={"updated_at": 999}),
            patch("app.services.generator._is_recently_updated", return_value=True),
            patch("app.services.generator._read_latest_filename", side_effect=fake_read_latest),
            patch("app.services.generator._fetch_all_data_parallel", new=mock_fetch),
            patch("app.services.generator._update_data_file", new=mock_update),
            patch("app.services.generator._schedule_cache_cleanup"),
        ):
            results = await generate_and_save_image(app)

        # moyuren 来自缓存，moyuren_cute 为新渲染结果
        assert results == {"moyuren": "moyuren_cached.jpg", "moyuren_cute": "cute_20260205.jpg"}
        # render 应只调用一次（渲染缺失模板）
        image_renderer.render.assert_awaited_once()


    @pytest.mark.asyncio
    async def test_concurrent_multi_template_render_respects_semaphore_and_batches_single_write(
        self, tmp_path: Path
    ) -> None:
        """多模板渲染应遵守 max_concurrent_renders 上限并合并为一次原子数据写入。"""
        from datetime import date
        from app.models.schemas import DailyDataFile
        from app.core.config import TemplateRenderConfig

        cache_dir = tmp_path / "cache"
        (cache_dir / "data").mkdir(parents=True, exist_ok=True)
        images_dir = cache_dir / "images"
        images_dir.mkdir(parents=True, exist_ok=True)
        business_date = date(2026, 2, 5)

        render_cfg = TemplateRenderConfig(max_concurrent_renders=2)
        templates_config = SimpleNamespace(
            items=[
                SimpleNamespace(name="tpl_a"),
                SimpleNamespace(name="tpl_b"),
                SimpleNamespace(name="tpl_c"),
            ],
            config=render_cfg,
        )
        config = MagicMock()
        config.paths = SimpleNamespace(cache_dir=str(cache_dir))
        config.get_templates_config.return_value = templates_config

        in_flight = 0
        peak_in_flight = 0

        async def fake_render(
            _data: dict[str, Any],
            template_name: str | None = None,
            *,
            now: datetime | None = None,
        ) -> str:
            nonlocal in_flight, peak_in_flight
            in_flight += 1
            peak_in_flight = max(peak_in_flight, in_flight)
            await asyncio.sleep(0.02)
            in_flight -= 1
            fname = f"{template_name}_20260205.jpg"
            (images_dir / fname).write_bytes(b"img")
            return fname

        data_computer = MagicMock()
        data_computer.compute.return_value = {"date": {"week_cn": "星期四", "lunar_date": "正月初八"}}
        image_renderer = SimpleNamespace(render=AsyncMock(side_effect=fake_render))
        app = _build_app(
            config,
            _build_services(
                data_computer=data_computer,
                image_renderer=image_renderer,
                cache_cleaner=MagicMock(),
            ),
            MagicMock(),
        )

        @asynccontextmanager
        async def _fake_file_lock(*args: object, **kwargs: object) -> AsyncIterator[None]:
            yield

        from app.services.generator import _update_data_file as real_update_data_file

        update_spy = AsyncMock(side_effect=real_update_data_file)
        with (
            patch("app.services.generator.async_file_lock", new=_fake_file_lock),
            patch(
                "app.services.generator.now_business",
                return_value=datetime.combine(business_date, time(12), tzinfo=timezone.utc),
            ),
            patch(
                "app.services.generator._fetch_all_data_parallel",
                new=AsyncMock(return_value={}),
            ),
            patch("app.services.generator.generate_variants", return_value=[]),
            patch("app.services.generator._update_data_file", new=update_spy),
            patch("app.services.generator._schedule_cache_cleanup"),
        ):
            results = await generate_and_save_image(app)

        assert peak_in_flight == 2
        assert results == {
            "tpl_a": "tpl_a_20260205.jpg",
            "tpl_b": "tpl_b_20260205.jpg",
            "tpl_c": "tpl_c_20260205.jpg",
        }
        update_spy.assert_awaited_once()
        stored = DailyDataFile.load(cache_dir / "data" / "2026-02-05.json")
        assert stored.images == results

    @pytest.mark.asyncio
    async def test_debounce_rerenders_stale_template_after_single_template_update(
        self, tmp_path: Path
    ) -> None:
        """单模板刚更新后立即全量生成时，只复用最新一轮的图片，并补渲属于更早轮次的其余模板。"""
        from datetime import date

        now_ts = 1_700_000_100.0
        cache_dir = tmp_path / "cache"
        data_dir = cache_dir / "data"
        images_dir = cache_dir / "images"
        data_dir.mkdir(parents=True, exist_ok=True)
        images_dir.mkdir(parents=True, exist_ok=True)
        business_date = date(2026, 2, 5)
        data_file = data_dir / f"{business_date.isoformat()}.json"
        data_file.write_text(
            json.dumps({
                "date": business_date.isoformat(),
                "updated": "2026/02/05 12:00:00",
                "updated_at": int((now_ts - 2) * 1000),
                "images": {
                    "moyuren": "moyuren_20260205_115958.jpg",
                    "moyuren_cute": "moyuren_cute_20260205_060000.jpg",
                },
            }),
            encoding="utf-8",
        )
        fresh_img = images_dir / "moyuren_20260205_115958.jpg"
        stale_img = images_dir / "moyuren_cute_20260205_060000.jpg"
        fresh_img.write_bytes(b"fresh")
        stale_img.write_bytes(b"stale")

        templates_config = MagicMock()
        templates_config.items = [
            SimpleNamespace(name="moyuren"),
            SimpleNamespace(name="moyuren_cute"),
        ]
        config = MagicMock()
        config.paths = SimpleNamespace(cache_dir=str(cache_dir))
        config.get_templates_config.return_value = templates_config

        rendered_templates: list[str] = []

        async def fake_render(
            _data: dict[str, Any], template_name: str, *, now: datetime
        ) -> str:
            rendered_templates.append(template_name)
            fname = f"{template_name}_new.jpg"
            (images_dir / fname).write_bytes(b"new")
            return fname

        data_computer = MagicMock()
        data_computer.compute.return_value = {"date": {"week_cn": "星期四"}}
        image_renderer = SimpleNamespace(render=AsyncMock(side_effect=fake_render))
        app = _build_app(
            config,
            _build_services(
                data_computer=data_computer,
                image_renderer=image_renderer,
                cache_cleaner=MagicMock(),
            ),
            MagicMock(),
        )

        @asynccontextmanager
        async def _fake_file_lock(*args: object, **kwargs: object) -> AsyncIterator[None]:
            yield

        with (
            patch("app.services.generator.time.time", return_value=now_ts),
            patch("app.services.generator.async_file_lock", new=_fake_file_lock),
            patch(
                "app.services.generator.now_business",
                return_value=datetime.combine(business_date, time(12), tzinfo=timezone.utc),
            ),
            patch(
                "app.services.generator._fetch_all_data_parallel",
                new=AsyncMock(return_value={}),
            ),
            patch("app.services.generator.generate_variants", return_value=[]),
            patch("app.services.generator._update_data_file", new=AsyncMock()),
            patch("app.services.generator._schedule_cache_cleanup"),
        ):
            results = await generate_and_save_image(app)

        assert rendered_templates == ["moyuren_cute"]
        assert results == {
            "moyuren": "moyuren_20260205_115958.jpg",
            "moyuren_cute": "moyuren_cute_new.jpg",
        }

    @pytest.mark.asyncio
    async def test_debounce_reuses_slow_batch_until_json_expires(
        self, tmp_path: Path
    ) -> None:
        """同一轮渲染耗时超过 10 秒时，先出的图仍整轮复用；JSON 过期后才重新渲染。"""
        from datetime import date

        now_ts = 1_700_000_100.0
        cache_dir = tmp_path / "cache"
        data_dir = cache_dir / "data"
        images_dir = cache_dir / "images"
        data_dir.mkdir(parents=True, exist_ok=True)
        images_dir.mkdir(parents=True, exist_ok=True)
        business_date = date(2026, 2, 5)
        data_file = data_dir / f"{business_date.isoformat()}.json"

        img_a = images_dir / "moyuren_20260205_115930.jpg"
        img_b = images_dir / "moyuren_cute_20260205_115930.jpg"
        img_a.write_bytes(b"a")
        img_b.write_bytes(b"b")
        # 同一轮先后出图，首张写入时间已超过防抖阈值
        os.utime(img_a, (now_ts - 25, now_ts - 25))
        os.utime(img_b, (now_ts - 3, now_ts - 3))

        templates_config = MagicMock()
        templates_config.items = [
            SimpleNamespace(name="moyuren"),
            SimpleNamespace(name="moyuren_cute"),
        ]
        config = MagicMock()
        config.paths = SimpleNamespace(cache_dir=str(cache_dir))
        config.get_templates_config.return_value = templates_config

        image_renderer = SimpleNamespace(
            render=AsyncMock(side_effect=lambda _d, template_name, *, now: f"{template_name}_rerendered.jpg")
        )
        data_computer = MagicMock()
        data_computer.compute.return_value = {"date": {"week_cn": "星期四"}}
        app = _build_app(
            config,
            _build_services(
                data_computer=data_computer,
                image_renderer=image_renderer,
                cache_cleaner=MagicMock(),
            ),
            MagicMock(),
        )

        @asynccontextmanager
        async def _fake_file_lock(*args: object, **kwargs: object) -> AsyncIterator[None]:
            yield

        # 场景 1：锁内发现另一轮刚落盘的 JSON，全部图片属于同一轮 -> 跳过渲染
        data_file.write_text(
            json.dumps({
                "date": business_date.isoformat(),
                "updated": "2026/02/05 12:00:00",
                "updated_at": int((now_ts - 2) * 1000),
                "images": {
                    "moyuren": "moyuren_20260205_115930.jpg",
                    "moyuren_cute": "moyuren_cute_20260205_115930.jpg",
                },
            }),
            encoding="utf-8",
        )
        fetch_mock = AsyncMock(return_value={})
        with (
            patch("app.services.generator.time.time", return_value=now_ts),
            patch("app.services.generator.async_file_lock", new=_fake_file_lock),
            patch(
                "app.services.generator.now_business",
                return_value=datetime.combine(business_date, time(12), tzinfo=timezone.utc),
            ),
            patch("app.services.generator._fetch_all_data_parallel", new=fetch_mock),
            patch("app.services.generator.generate_variants", return_value=[]),
            patch("app.services.generator._update_data_file", new=AsyncMock()),
            patch("app.services.generator._schedule_cache_cleanup"),
        ):
            dedup_results = await generate_and_save_image(app)

        assert dedup_results == {
            "moyuren": "moyuren_20260205_115930.jpg",
            "moyuren_cute": "moyuren_cute_20260205_115930.jpg",
        }
        fetch_mock.assert_not_awaited()
        image_renderer.render.assert_not_awaited()

        # 场景 2：JSON 的 updated_at 已超过 10 秒 -> 即使图片属于最新一轮也不跳过
        data_file.write_text(
            json.dumps({
                "date": business_date.isoformat(),
                "updated": "2026/02/05 11:59:00",
                "updated_at": int((now_ts - 30) * 1000),
                "images": {
                    "moyuren": "moyuren_20260205_115930.jpg",
                    "moyuren_cute": "moyuren_cute_20260205_115930.jpg",
                },
            }),
            encoding="utf-8",
        )
        with (
            patch("app.services.generator.time.time", return_value=now_ts),
            patch("app.services.generator.async_file_lock", new=_fake_file_lock),
            patch(
                "app.services.generator.now_business",
                return_value=datetime.combine(business_date, time(12), tzinfo=timezone.utc),
            ),
            patch("app.services.generator._fetch_all_data_parallel", new=fetch_mock),
            patch("app.services.generator.generate_variants", return_value=[]),
            patch("app.services.generator._update_data_file", new=AsyncMock()),
            patch("app.services.generator._schedule_cache_cleanup"),
        ):
            rerender_results = await generate_and_save_image(app)

        assert rerender_results == {
            "moyuren": "moyuren_rerendered.jpg",
            "moyuren_cute": "moyuren_cute_rerendered.jpg",
        }
        fetch_mock.assert_awaited_once()
        assert image_renderer.render.await_count == 2


class TestImageGeneratorFailureCooldown:
    """测试按需生成失败冷却机制。"""

    @staticmethod
    def _build_app(
        generator: ImageGenerator,
        names: tuple[str, ...] = ("moyuren", "cute"),
        cooldown_sec: int = 60,
    ) -> MagicMock:
        from app.core.config import TemplateRenderConfig

        templates_config = SimpleNamespace(
            items=[SimpleNamespace(name=name) for name in names],
            config=TemplateRenderConfig(generation_failure_cooldown_sec=cooldown_sec),
        )
        config = MagicMock()
        config.get_templates_config.return_value = templates_config
        return _build_app(config, _build_services(generator=generator))

    @pytest.mark.asyncio
    async def test_on_demand_rejected_during_cooldown_and_recovers_after_expiry(self) -> None:
        """冷却期内按需请求被拒且不触发流水线，期满后恢复执行并清除记录。"""
        generator = ImageGenerator()
        app = self._build_app(generator, names=("moyuren",), cooldown_sec=60)
        clock = [1000.0]

        with (
            patch("app.services.generator.time.monotonic", side_effect=lambda: clock[0]),
            patch.object(
                generator,
                "_generate_and_save_image",
                new=AsyncMock(
                    side_effect=[StorageError("failed"), {"moyuren": "ok.jpg"}]
                ),
            ) as pipeline,
        ):
            with pytest.raises(StorageError):
                await generator.generate(app, "moyuren", on_demand=True)
            assert pipeline.await_count == 1

            # 冷却期内直接拒绝，不触发底层流水线，retry_after 向上取整
            clock[0] = 1010.2
            with pytest.raises(GenerationCooldownError) as exc_info:
                await generator.generate(app, "moyuren", on_demand=True)
            assert exc_info.value.retry_after == 50
            assert pipeline.await_count == 1

            # 不足 1 秒时仍向上取整为 1
            clock[0] = 1059.8
            with pytest.raises(GenerationCooldownError) as exc_info:
                await generator.generate(app, "moyuren", on_demand=True)
            assert exc_info.value.retry_after == 1
            assert pipeline.await_count == 1

            # 冷却期满恢复执行并成功清除记录
            clock[0] = 1060.0
            result = await generator.generate(app, "moyuren", on_demand=True)
            assert result == {"moyuren": "ok.jpg"}
            assert pipeline.await_count == 2
            assert generator._failed_at == {}

    @pytest.mark.asyncio
    async def test_cooldown_zero_disables_rejection(self) -> None:
        """配置 generation_failure_cooldown_sec=0 时禁用按需失败冷却。"""
        generator = ImageGenerator()
        app = self._build_app(generator, names=("moyuren",), cooldown_sec=0)
        clock = [500.0]

        with (
            patch("app.services.generator.time.monotonic", side_effect=lambda: clock[0]),
            patch.object(
                generator,
                "_generate_and_save_image",
                new=AsyncMock(
                    side_effect=[StorageError("failed"), {"moyuren": "ok.jpg"}]
                ),
            ) as pipeline,
        ):
            with pytest.raises(StorageError):
                await generator.generate(app, "moyuren", on_demand=True)
            result = await generator.generate(app, "moyuren", on_demand=True)

        assert result == {"moyuren": "ok.jpg"}
        assert pipeline.await_count == 2

    @pytest.mark.asyncio
    async def test_non_on_demand_triggers_bypass_cooldown_and_clear_on_success(self) -> None:
        """定时、启动与手动触发不受冷却限制，且成功后清除对应模板冷却。"""
        generator = ImageGenerator()
        app = self._build_app(generator, names=("moyuren",), cooldown_sec=60)
        clock = [200.0]

        with (
            patch("app.services.generator.time.monotonic", side_effect=lambda: clock[0]),
            patch.object(
                generator,
                "_generate_and_save_image",
                new=AsyncMock(
                    side_effect=[
                        StorageError("first fail"),
                        StorageError("scheduled fail"),
                        StorageError("startup fail"),
                        {"moyuren": "manual_ok.jpg"},
                        {"moyuren": "ondemand_ok.jpg"},
                    ]
                ),
            ) as pipeline,
        ):
            with pytest.raises(StorageError):
                await generator.generate(app, "moyuren", on_demand=True)

            clock[0] = 205.0
            with pytest.raises(StorageError):
                await generate_and_save_image(app, trigger="scheduled")
            with pytest.raises(StorageError):
                await generate_and_save_image(app, trigger="startup")
            manual_result = await generate_and_save_image(app, trigger="manual")
            assert manual_result == {"moyuren": "manual_ok.jpg"}

            # 手动触发成功后冷却记录已清除，按需请求立即恢复
            on_demand_result = await generate_and_save_image(
                app, "moyuren", on_demand=True
            )
            assert on_demand_result == {"moyuren": "ondemand_ok.jpg"}
            assert pipeline.await_count == 5

    @pytest.mark.asyncio
    async def test_partial_failure_cools_only_missing_template_and_all_template_rule(
        self,
    ) -> None:
        """部分失败仅冷却缺失模板；未指定模板仅当全部模板都在冷却期才拒绝。"""
        generator = ImageGenerator()
        app = self._build_app(generator, names=("moyuren", "cute"), cooldown_sec=60)
        clock = [1000.0]

        with (
            patch("app.services.generator.time.monotonic", side_effect=lambda: clock[0]),
            patch.object(
                generator,
                "_generate_and_save_image",
                new=AsyncMock(
                    side_effect=[
                        {"moyuren": "m1.jpg"},  # 全量中 cute 失败
                        {"moyuren": "m2.jpg", "cute": "c2.jpg"},  # 全量仍允许（moyuren 未冷却）
                        StorageError("moyuren failed"),
                        StorageError("cute failed"),
                    ]
                ),
            ) as pipeline,
        ):
            partial = await generator.generate(app, on_demand=True)
            assert partial == {"moyuren": "m1.jpg"}

            clock[0] = 1005.0
            # 缺失模板 cute 被拒绝
            with pytest.raises(GenerationCooldownError) as exc_info:
                await generator.generate(app, "cute", on_demand=True)
            assert exc_info.value.retry_after == 55
            assert pipeline.await_count == 1

            # 未指定模板时因为 moyuren 不在冷却期，不被拒绝
            full_ok = await generator.generate(app, on_demand=True)
            assert full_ok == {"moyuren": "m2.jpg", "cute": "c2.jpg"}
            assert generator._failed_at == {}

            # 两个模板在不同时间分别失败，均在冷却期内时全量按需请求被拒，且 Retry-After 取最早解禁剩余秒数
            clock[0] = 1100.0
            with pytest.raises(StorageError):
                await generator.generate(app, "moyuren", on_demand=True)
            clock[0] = 1120.0
            with pytest.raises(StorageError):
                await generator.generate(app, "cute", on_demand=True)

            clock[0] = 1130.0
            with pytest.raises(GenerationCooldownError) as all_exc:
                await generator.generate(app, on_demand=True)
            assert all_exc.value.retry_after == 30
            assert pipeline.await_count == 4

    @pytest.mark.asyncio
    async def test_busy_error_and_cancellation_do_not_record_cooldown(self) -> None:
        """锁繁忙（GenerationBusyError）和任务取消都不计入失败冷却。"""
        generator = ImageGenerator()
        app = self._build_app(generator, names=("moyuren",), cooldown_sec=60)
        clock = [100.0]
        started = asyncio.Event()

        async def cancel_target(*args: object, **kwargs: object) -> dict[str, str]:
            started.set()
            await asyncio.Event().wait()
            return {}

        with patch("app.services.generator.time.monotonic", side_effect=lambda: clock[0]):
            with patch.object(
                generator,
                "_generate_and_save_image",
                new=AsyncMock(side_effect=GenerationBusyError("locked")),
            ):
                with pytest.raises(GenerationBusyError):
                    await generator.generate(app, "moyuren", on_demand=True)
            assert generator._failed_at == {}

            with patch.object(generator, "_generate_and_save_image", side_effect=cancel_target):
                task = asyncio.create_task(
                    generator.generate(app, "moyuren", on_demand=True)
                )
                await started.wait()
                await generator.shutdown()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert generator._failed_at == {}

            # 后续按需请求不受阻碍
            with patch.object(
                generator,
                "_generate_and_save_image",
                new=AsyncMock(return_value={"moyuren": "ok.jpg"}),
            ) as pipeline:
                assert await generator.generate(app, "moyuren", on_demand=True) == {
                    "moyuren": "ok.jpg"
                }
                pipeline.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unconfigured_template_not_recorded_and_removed_templates_pruned(
        self,
    ) -> None:
        """仅记录当前配置中存在的模板名，且移除的模板记录会被清理以防字典无界增长。"""
        generator = ImageGenerator()
        app = self._build_app(generator, names=("moyuren", "cute"), cooldown_sec=60)
        clock = [300.0]

        with (
            patch("app.services.generator.time.monotonic", side_effect=lambda: clock[0]),
            patch.object(
                generator,
                "_generate_and_save_image",
                new=AsyncMock(
                    side_effect=[
                        ValueError("Template not found: ghost"),
                        StorageError("cute failed"),
                        {"moyuren": "ok.jpg"},
                    ]
                ),
            ),
        ):
            with pytest.raises(ValueError):
                await generator.generate(app, "ghost", on_demand=True)
            assert "ghost" not in generator._failed_at

            with pytest.raises(StorageError):
                await generator.generate(app, "cute", on_demand=True)
            assert set(generator._failed_at) == {"cute"}

            # 热重载移除了 cute，仅剩 moyuren
            app.state.config.get_templates_config.return_value.items = [
                SimpleNamespace(name="moyuren")
            ]
            assert await generator.generate(app, "moyuren", on_demand=True) == {
                "moyuren": "ok.jpg"
            }
            assert "cute" not in generator._failed_at

    @pytest.mark.asyncio
    async def test_on_demand_joins_covering_inflight_task_during_cooldown(self) -> None:
        """冷却期内若已有覆盖目标模板的在途任务（如定时触发），按需请求应直接加入而非拒绝。"""
        generator = ImageGenerator()
        app = self._build_app(generator, names=("moyuren",), cooldown_sec=60)
        clock = [400.0]
        started = asyncio.Event()
        release = asyncio.Event()

        async def scheduled_run(*args: object, **kwargs: object) -> dict[str, str]:
            started.set()
            await release.wait()
            return {"moyuren": "fresh.jpg"}

        with patch("app.services.generator.time.monotonic", side_effect=lambda: clock[0]):
            with patch.object(
                generator,
                "_generate_and_save_image",
                new=AsyncMock(side_effect=StorageError("initial fail")),
            ):
                with pytest.raises(StorageError):
                    await generator.generate(app, "moyuren", on_demand=True)

            clock[0] = 410.0
            with patch.object(
                generator, "_generate_and_save_image", side_effect=scheduled_run
            ) as pipeline:
                scheduled = asyncio.create_task(
                    generator.generate(app, trigger="scheduled")
                )
                await started.wait()
                on_demand = asyncio.create_task(
                    generator.generate(app, "moyuren", on_demand=True)
                )
                await asyncio.sleep(0)
                release.set()
                scheduled_res, on_demand_res = await asyncio.gather(scheduled, on_demand)

        assert scheduled_res is on_demand_res
        assert on_demand_res == {"moyuren": "fresh.jpg"}
        pipeline.assert_awaited_once()
        assert generator._failed_at == {}
