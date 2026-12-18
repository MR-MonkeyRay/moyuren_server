"""图片生成服务模块。"""

import asyncio
import logging
import math
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

from fastapi import FastAPI

from app.core.config import NotifyTrigger
from app.core.errors import GenerationBusyError, GenerationCooldownError, StorageError
from app.core.filelock import FileLockTimeout, async_file_lock, run_in_thread_shielded
from app.core.metrics import (
    GenerationResult,
    record_generation_duration,
    record_render_duration,
)
from app.core.network import safe_exception_for_log
from app.core.services import AppServices
from app.models.schemas import DailyDataFile, ImageVariant
from app.services.cache import CacheCleaner
from app.services.calendar import get_display_timezone, now_business
from app.services.compute_helpers import close_a_shares_on_holidays
from app.services.daily_cache import DailyCache
from app.services.variants import generate_variants

INFLIGHT_WAIT_TIMEOUT_SEC = 90
_IMAGE_TIMESTAMP_PATTERN = re.compile(r"_(\d{8}_\d{6})\.jpg$")

# 保留后台清理任务的引用，直到完成回调将其释放。
_cleanup_tasks: set[asyncio.Task[None]] = set()


def _read_data_file(data_file: Path) -> dict | None:
    """读取 data 文件内容"""
    try:
        return DailyDataFile.load(data_file).model_dump(mode="json", exclude_unset=True)
    except StorageError:
        return None


def _is_recently_updated(state_data: dict, threshold_sec: int = 10) -> bool:
    """检查 state 是否在阈值时间内更新"""
    updated_at = state_data.get("updated_at")
    if not isinstance(updated_at, (int, float)) or isinstance(updated_at, bool):
        return False
    if updated_at <= 0:
        return False
    updated_time = updated_at / 1000
    return time.time() - updated_time < threshold_sec


def _cached_image_exists(images_dir: Path, filename: str) -> bool:
    """检查缓存图片文件是否存在于图片目录中"""
    if "/" in filename or "\\" in filename or ".." in filename:
        return False

    image_path = images_dir / filename
    try:
        return image_path.resolve().parent == images_dir.resolve() and image_path.is_file()
    except (OSError, ValueError):
        return False


def _image_snapshot_time(filename: object) -> datetime:
    """解析图片文件名中的业务快照时间（同一轮生成的图片相同）；无法解析时视为最旧。"""
    match = _IMAGE_TIMESTAMP_PATTERN.search(filename) if isinstance(filename, str) else None
    try:
        return datetime.strptime(match[1], "%Y%m%d_%H%M%S") if match else datetime.min
    except ValueError:
        return datetime.min


def _read_latest_filename(data_file: Path, template_name: str | None = None) -> str | None:
    """读取 data 文件中的最新文件名

    Args:
        data_file: 数据文件路径。
        template_name: 可选，要查找的模板名称。

    Returns:
        文件名，如果读取失败则返回 None
    """
    try:
        images = DailyDataFile.load(data_file).images
        if not template_name:
            return next(iter(images.values()), None)
        return images.get(template_name)
    except StorageError:
        return None


async def _fetch_all_data_parallel(
    app: FastAPI, logger: logging.Logger, now: datetime | None = None
) -> dict[str, Any]:
    """并发拉取全部数据源并汇总降级来源列表。

    Args:
        app: FastAPI 应用实例。
        logger: 日志记录器。
        now: 可选业务时间快照；用于将各日级缓存与股票行情对齐到同一时间基准。

    Returns:
        合并后的原始数据字典（含 stale_sources），单项失败时回退对应空值。
    """
    services: AppServices = app.state.services
    data_fetcher = services.data_fetcher
    holiday_service = services.holiday_service
    fun_content_service = services.fun_content_service
    kfc_service = services.kfc_service
    stock_index_service = services.stock_index_service
    gold_price_service = services.gold_price_service
    daily_english_service = services.daily_english_service
    stale_sources: list[str] = []

    target_date = now.date() if now is not None else None

    async def get_cached_data(service: DailyCache[Any]) -> Any:
        """基于同一业务日期快照读取缓存，并在其他调用方更新前记录降级状态。"""
        if target_date is not None and isinstance(service, DailyCache):
            data = await service.get(target_date=target_date)
        else:
            data = await service.get()
        # last_outcome 为服务实例共享属性，须在 await get() 返回后立即读取，避免被后续并发请求覆盖
        if data is not None and getattr(service, "last_outcome", None) == "stale":
            stale_sources.append(service.namespace)
        return data

    # 定义获取任务
    async def fetch_api_data() -> dict[str, Any]:
        """拉取新闻源数据，未启用或失败时返回空字典。"""
        if not data_fetcher:
            return {}
        try:
            data = await get_cached_data(data_fetcher)
            return data if data is not None else {}
        except Exception as e:
            logger.warning("Failed to fetch API data: %s", safe_exception_for_log(e))
            return {}

    async def fetch_holidays() -> tuple[list[Any], list[str]]:
        """拉取节假日与补班日期列表，未启用或失败时返回两个空列表。"""
        if not holiday_service:
            return [], []
        try:
            payload = await get_cached_data(holiday_service)
            if isinstance(payload, dict):
                holidays = payload.get("holidays", [])
                make_up_workdays = payload.get("make_up_workdays", [])
                return (
                    holidays if isinstance(holidays, list) else [],
                    make_up_workdays if isinstance(make_up_workdays, list) else [],
                )
            return [], []
        except Exception as e:
            logger.warning("Failed to fetch holidays: %s", safe_exception_for_log(e))
            return [], []

    async def fetch_fun_content() -> dict[str, Any] | None:
        """拉取趣味内容，未启用或失败时返回 None。"""
        if not fun_content_service:
            return None
        try:
            return await get_cached_data(fun_content_service)
        except Exception as e:
            logger.warning("Failed to fetch fun content: %s", safe_exception_for_log(e))
            return None

    async def fetch_kfc() -> str | None:
        """拉取疯狂星期四文案，未启用或失败时返回 None。"""
        if not kfc_service:
            return None
        try:
            return await get_cached_data(kfc_service)
        except Exception as e:
            logger.warning("Failed to fetch KFC content: %s", safe_exception_for_log(e))
            return None

    async def fetch_stock_indices() -> dict[str, Any] | None:
        """拉取股票指数并识别旧缓存降级，未启用或失败时返回 None。"""
        if not stock_index_service:
            return None
        try:
            data = (
                await stock_index_service.fetch_indices(now=now)
                if now is not None
                else await stock_index_service.fetch_indices()
            )
            # 失败占位数据同样带 is_stale，但已在模板中显示"数据更新失败"，不算缓存降级
            if data.get("is_stale") and not data.get("is_data_missing"):
                stale_sources.append("stock_index")
            return data
        except Exception as e:
            logger.warning("Failed to fetch stock indices: %s", safe_exception_for_log(e))
            return None

    async def fetch_gold_price() -> dict[str, Any] | None:
        """拉取金价数据，未启用或失败时返回 None。"""
        if not gold_price_service:
            return None
        try:
            return await get_cached_data(gold_price_service)
        except Exception as e:
            logger.warning("Failed to fetch gold price: %s", safe_exception_for_log(e))
            return None

    async def fetch_daily_english() -> dict[str, Any] | None:
        """拉取每日英语数据，未启用或失败时返回 None。"""
        if not daily_english_service:
            return None
        try:
            return await get_cached_data(daily_english_service)
        except Exception as e:
            logger.warning("Failed to fetch daily english: %s", safe_exception_for_log(e))
            return None

    # 并行执行所有获取任务
    (
        api_data_result,
        holiday_payload_result,
        fun_content_result,
        kfc_result,
        stock_indices_result,
        gold_price_result,
        daily_english_result,
    ) = await asyncio.gather(
        fetch_api_data(),
        fetch_holidays(),
        fetch_fun_content(),
        fetch_kfc(),
        fetch_stock_indices(),
        fetch_gold_price(),
        fetch_daily_english(),
    )

    # 将结果合并到 raw_data，并确保类型安全
    # 确保 raw_data 为字典（缓存损坏时 DailyCache.get() 可能返回其他类型）
    if not isinstance(api_data_result, dict):
        logger.warning(
            "raw_data is not dict (got %s), using empty dict", type(api_data_result).__name__
        )
        raw_data = {}
    else:
        raw_data = dict(api_data_result)
    holidays_result, make_up_workdays_result = cast(
        tuple[list[Any], list[str]], holiday_payload_result
    )
    raw_data["holidays"] = holidays_result
    raw_data["make_up_workdays"] = make_up_workdays_result
    raw_data["fun_content"] = fun_content_result
    raw_data["kfc_copy"] = kfc_result
    raw_data["stock_indices"] = stock_indices_result
    raw_data["gold_price"] = gold_price_result
    raw_data["daily_english"] = daily_english_result
    raw_data["stale_sources"] = sorted(set(stale_sources))

    # 记录获取结果（仅统计实际 API 数据的键，不含合并字段）
    api_keys = [k for k in raw_data if k not in ("holidays", "make_up_workdays", "fun_content", "kfc_copy", "stock_indices", "gold_price", "daily_english", "stale_sources")]
    logger.info("Fetched data: %d API endpoints, parallel fetch completed", len(api_keys))
    if holidays_result:
        logger.info("Fetched %d holidays", len(holidays_result))
    if fun_content_result and isinstance(fun_content_result, dict):
        logger.info("Fetched fun content: %s", fun_content_result.get("title"))
    if kfc_result:
        logger.info("Fetched KFC Crazy Thursday content")
    if stock_indices_result and isinstance(stock_indices_result, dict):
        logger.info("Fetched %d stock indices", len(stock_indices_result.get("items", [])))
    if gold_price_result and isinstance(gold_price_result, dict):
        logger.info("Fetched gold price: %s", gold_price_result.get("today_price"))
    if daily_english_result and isinstance(daily_english_result, dict):
        logger.info("Fetched daily english: %s", daily_english_result.get("word"))

    return raw_data


def _schedule_cache_cleanup(cache_cleaner: CacheCleaner, logger: logging.Logger) -> None:
    """创建不阻塞主流程的后台缓存清理任务，异常仅记日志。"""

    async def _cleanup_task() -> None:
        """在工作线程中执行过期缓存清理。"""
        try:
            result: dict[str, Any] = await asyncio.to_thread(cache_cleaner.cleanup)
            if result.get("deleted_files", 0) > 0:
                logger.info(
                    "Cleaned up %d expired cache file(s), freed %.1f KB",
                    result["deleted_files"],
                    result["freed_bytes"] / 1024,
                )
        except Exception as e:
            logger.warning("Cache cleanup failed: %s", e)

    task = asyncio.create_task(_cleanup_task())
    _cleanup_tasks.add(task)
    task.add_done_callback(_cleanup_tasks.discard)


class ImageGenerator:
    """应用内共享图片生成任务，避免重复获取数据和渲染。"""

    def __init__(self) -> None:
        """初始化当前任务、覆盖的模板集合与按模板记录的失败冷却状态。"""
        self._task: asyncio.Task[dict[str, str]] | None = None
        self._templates: frozenset[str] = frozenset()
        self._failed_at: dict[str, float] = {}
        self._notification_tasks: set[asyncio.Task[None]] = set()
        self._notification_images: dict[str, str] = {}
        self._notification_data: dict[str, Any] | None = None

    async def generate(
        self,
        app: FastAPI,
        template_name: str | None = None,
        trigger: NotifyTrigger = "manual",
        *,
        on_demand: bool = False,
    ) -> dict[str, str]:
        """复用已覆盖目标模板的在途生成任务；若未覆盖则等在途任务结束后补渲缺失模板。"""
        deadline = asyncio.get_running_loop().time() + INFLIGHT_WAIT_TIMEOUT_SEC
        while self._task is not None and not self._task.done():
            task = self._task
            # 全模板请求须由在途任务覆盖全部已配置模板，否则等其结束后另起一轮
            targets = (
                frozenset((template_name,)) if template_name
                else frozenset(item.name for item in app.state.config.get_templates_config().items)
            )
            covered = targets <= self._templates
            wait_timeout = asyncio.timeout_at(deadline)
            try:
                # shield 保证单个等待方断连或超时退出时，不取消其他请求正在共享的底层生成任务
                async with wait_timeout:
                    result = await asyncio.shield(task)
            except TimeoutError as exc:
                if wait_timeout.expired():
                    app.state.logger.info("Image generation wait timed out (in-process)")
                    raise GenerationBusyError("Image generation wait timed out") from exc
                if covered:
                    raise
                continue
            except Exception:
                if covered:
                    raise
                continue
            if covered:
                return result

        # 此处同步读取模板配置并检查冷却，确保从退出上方 while 检查到挂载 self._task 之间无 await 挂起点，防止并发协程重复建任务
        templates_config = app.state.config.get_templates_config()
        configured = frozenset(item.name for item in templates_config.items)
        targets = frozenset((template_name,)) if template_name else configured
        if on_demand:
            remaining = self._cooldown_remaining(
                targets, templates_config.config.generation_failure_cooldown_sec
            )
            if remaining > 0:
                app.state.logger.info(
                    "On-demand generation rejected during failure cooldown (template=%s, remaining=%.1fs)",
                    template_name or "all",
                    remaining,
                )
                raise GenerationCooldownError(retry_after=remaining)
        self._templates = targets
        task = asyncio.create_task(
            self._run_and_record(app, template_name, trigger, targets, configured)
        )
        self._task = task
        task.add_done_callback(self._generation_done)
        return await asyncio.shield(task)

    def _cooldown_remaining(self, targets: frozenset[str], cooldown_sec: int) -> float:
        """返回距任一目标模板可再次按需生成的最短秒数；非正数表示无需等待。"""
        now = time.monotonic()
        return min(
            (self._failed_at.get(name, -math.inf) + cooldown_sec - now for name in targets),
            default=0.0,
        )

    async def _run_and_record(
        self,
        app: FastAPI,
        template_name: str | None,
        trigger: NotifyTrigger,
        targets: frozenset[str],
        configured: frozenset[str],
    ) -> dict[str, str]:
        """执行生成，并在任务结束前更新各模板的失败时间；锁繁忙与取消不算失败。"""
        images: dict[str, str] = {}
        try:
            images = await self._generate_and_save_image(app, template_name, trigger)
        except GenerationBusyError:
            raise
        except Exception:
            self._record_failures(targets, configured, images)
            raise
        self._record_failures(targets, configured, images)
        return images

    def _record_failures(
        self, targets: frozenset[str], configured: frozenset[str], images: dict[str, str]
    ) -> None:
        """将未出图的目标模板记为刚刚失败，清除已成功或已移出配置的模板记录。"""
        now = time.monotonic()
        failed = dict.fromkeys((targets & configured) - images.keys(), now)
        self._failed_at = {
            name: failed_at
            for name, failed_at in (self._failed_at | failed).items()
            if name in configured and name not in images
        }

    def _generation_done(self, task: asyncio.Task[dict[str, str]]) -> None:
        """清理已结束的任务引用，并消费未捕获异常以抑制 asyncio 未取异常告警。"""
        if self._task is task:
            self._task = None
            self._templates = frozenset()
        if not task.cancelled():
            task.exception()

    async def shutdown(self) -> None:
        """关闭依赖服务前取消并等待生成、通知及后台缓存清理任务。"""
        task = self._task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        notification_tasks = tuple(self._notification_tasks)
        for notification_task in notification_tasks:
            notification_task.cancel()
        if notification_tasks:
            await asyncio.gather(*notification_tasks, return_exceptions=True)
        cleanup_tasks = tuple(_cleanup_tasks)
        if cleanup_tasks:
            await asyncio.gather(*cleanup_tasks, return_exceptions=True)

    async def _generate_and_save_image(
        self,
        app: FastAPI,
        template_name: str | None = None,
        trigger: NotifyTrigger = "manual",
    ) -> dict[str, str]:
        """执行单次共享生成任务，判定模板完成度、异步触发通知并上报一次总耗时。"""
        started = time.monotonic()
        result: GenerationResult = "failure"
        try:
            images = await self._run_generation(app, template_name)
            templates = await asyncio.to_thread(
                app.state.config.get_templates_config
            )
            expected = {template_name} if template_name else {item.name for item in templates.items}
            result = "success" if expected.issubset(images) else "partial"
            try:
                self._schedule_notification(app, trigger)
            except Exception as exc:
                # 通知只是附带动作，任何调度异常都不能让已成功的生成失败
                app.state.logger.warning(
                    "Webhook notification scheduling failed: %s", type(exc).__name__
                )
            return images
        finally:
            record_generation_duration(time.monotonic() - started, result)

    def _schedule_notification(self, app: FastAPI, trigger: NotifyTrigger) -> None:
        """调度本次渲染图片的通知推送。"""
        services: AppServices | None = getattr(app.state, "services", None)
        notifier = getattr(services, "notifier", None)
        notify_config = getattr(app.state.config, "notify", None)
        images = dict(self._notification_images)
        data = self._notification_data
        if (
            notifier is None
            or notify_config is None
            or trigger not in notify_config.triggers
            or not images
            or data is None
        ):
            return

        async def _notify() -> None:
            try:
                await notifier.notify(images=images, data=data, trigger=trigger)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                app.state.logger.warning(
                    "Webhook notification task failed: %s", type(exc).__name__
                )

        task = asyncio.create_task(_notify())
        self._notification_tasks.add(task)
        task.add_done_callback(self._notification_tasks.discard)

    async def _run_generation(
        self, app: FastAPI, template_name: str | None = None
    ) -> dict[str, str]:
        """在跨进程文件锁内完成取数、计算、受限并发渲染与原子落盘。

        Args:
            app: FastAPI 应用实例。
            template_name: 指定渲染的模板名；为 None 时渲染全部已发现模板。

        Returns:
            本次已就绪（含锁内 10 秒防抖命中及新落盘成功）的模板名到图片文件名映射。

        Raises:
            ValueError: 指定模板不存在。
            StorageError: 未配置模板，或没有任何模板成功落盘。
            GenerationBusyError: 等待跨进程文件锁超时。
        """
        services: AppServices = app.state.services
        logger = app.state.logger
        config = app.state.config
        cache_dir = Path(config.paths.cache_dir)
        data_dir = cache_dir / "data"
        images_dir = cache_dir / "images"
        self._notification_images = {}
        self._notification_data = None

        # 确定要渲染的模板
        templates_config = await asyncio.to_thread(config.get_templates_config)
        if template_name:
            templates_to_render = [templates_config.get_template(template_name)]
        else:
            templates_to_render = list(templates_config.items)

        if not templates_to_render:
            raise StorageError("No templates configured for rendering")

        lock_file = cache_dir / ".generation.lock"
        try:
            async with async_file_lock(lock_file, timeout=5.0):
                now = now_business()
                business_date = now.date()
                pre_cached: dict[str, str] = {}
                # 拿到跨进程锁后二次检查：若其他进程或前序任务刚在 10 秒内落盘，直接复用最新一轮的图片，仅补渲缺失或属于更早轮次的模板。
                # 轮次按文件名中的快照时间区分，不看文件写入时间：单轮渲染可能超过 10 秒，先出的图不应被当成旧图
                today_str = business_date.isoformat()
                data_file = data_dir / f"{today_str}.json"
                if data_file.exists():
                    data = _read_data_file(data_file)
                    if data and _is_recently_updated(data, threshold_sec=10):
                        images = data.get("images")
                        latest = max(
                            map(_image_snapshot_time, images.values() if isinstance(images, dict) else ()),
                            default=datetime.min,
                        )
                        cached_results: dict[str, str] = {}
                        missing_templates = []
                        for t in templates_to_render:
                            fn = _read_latest_filename(data_file, t.name)
                            if (
                                fn
                                and latest - _image_snapshot_time(fn) < timedelta(seconds=10)
                                and _cached_image_exists(images_dir, fn)
                            ):
                                cached_results[t.name] = fn
                            else:
                                missing_templates.append(t)
                        if not missing_templates:
                            logger.info(
                                "All %d template(s) recently updated, skipping generation",
                                len(templates_to_render),
                            )
                            return cached_results
                        # 仅渲染缺失或陈旧的模板，保留已缓存的结果
                        templates_to_render = missing_templates
                        pre_cached = cached_results
                        logger.info(
                            "Found %d cached, %d to render",
                            len(cached_results),
                            len(missing_templates),
                        )

                logger.info("Starting image generation for %d template(s)...", len(templates_to_render))

                # 1. 并行获取所有数据源（使用缓存服务）
                raw_data = await _fetch_all_data_parallel(app, logger, now=now)

                # 2. 计算模板上下文（所有模板共用一次计算结果）
                template_data = services.data_computer.compute(raw_data, now=now)
                logger.info("Template data computed")

                # 3. 受限并发渲染多模板并合并原子写入数据文件
                results: dict[str, str] = dict(pre_cached)
                failed_templates: list[str] = []
                raw_conc = getattr(
                    getattr(templates_config, "config", None),
                    "max_concurrent_renders",
                    2,
                )
                max_conc = (
                    raw_conc
                    if isinstance(raw_conc, int)
                    and not isinstance(raw_conc, bool)
                    and raw_conc >= 1
                    else 2
                )
                # 用信号量限制同时打开的 Playwright 渲染页数，防止多模板并发峰值撑爆容器内存
                render_semaphore = asyncio.Semaphore(max_conc)

                async def _render_single_template(
                    template_item: Any,
                ) -> tuple[str, str | None, list[ImageVariant]]:
                    tname = template_item.name
                    async with render_semaphore:
                        try:
                            t_start = time.monotonic()
                            try:
                                filename = await services.image_renderer.render(
                                    template_data,
                                    template_name=tname,
                                    now=now,
                                )
                            finally:
                                record_render_duration(tname, time.monotonic() - t_start)
                            t_elapsed = time.monotonic() - t_start
                            logger.info(
                                "Image rendered for '%s': %s (%.1fs)",
                                tname,
                                filename,
                                t_elapsed,
                            )

                            image_variants: list[ImageVariant] = []
                            try:
                                image_variants = await run_in_thread_shielded(
                                    generate_variants,
                                    images_dir / filename,
                                    templates_config.config,
                                    logger,
                                )
                            except Exception as exc:
                                logger.warning(
                                    "Image variants failed for '%s': %s", tname, exc
                                )
                            return tname, filename, image_variants
                        except Exception:
                            logger.exception("Failed to render template '%s'", tname)
                            return tname, None, []

                render_outcomes = await asyncio.gather(
                    *(_render_single_template(item) for item in templates_to_render)
                )
                newly_rendered: dict[str, str] = {}
                newly_variants: dict[str, list[ImageVariant]] = {}
                for tname, filename, image_variants in render_outcomes:
                    if filename is None:
                        failed_templates.append(tname)
                    else:
                        newly_rendered[tname] = filename
                        newly_variants[tname] = image_variants

                if newly_rendered:
                    try:
                        first_tname, first_filename = next(iter(newly_rendered.items()))
                        update_kwargs: dict[str, Any] = {
                            "data_dir": str(data_dir),
                            "filename": first_filename,
                            "template_data": template_data,
                            "raw_data": raw_data,
                            "config": config,
                            "template_name": first_tname,
                            "now": now,
                            "image_variants": newly_variants[first_tname],
                        }
                        if len(newly_rendered) > 1:
                            update_kwargs["batch_images"] = dict(newly_rendered)
                            update_kwargs["batch_variants"] = dict(newly_variants)
                        notification_data = await _update_data_file(**update_kwargs)
                        results.update(newly_rendered)
                        self._notification_images.update(newly_rendered)
                        if isinstance(notification_data, dict):
                            self._notification_data = notification_data
                    except Exception:
                        logger.exception(
                            "Failed to persist daily data file for template(s): %s",
                            ", ".join(newly_rendered),
                        )
                        failed_templates.extend(newly_rendered.keys())

                if not results:
                    raise StorageError("All templates failed to render")

                if failed_templates:
                    logger.warning(
                        "Partial render failure: %d template(s) failed: %s",
                        len(failed_templates),
                        ", ".join(failed_templates),
                    )

                # 4. 清理旧缓存（后台执行，无需等待，不阻塞生成流程）
                _schedule_cache_cleanup(services.cache_cleaner, logger)

                return results
        except FileLockTimeout as exc:
            logger.warning("Image generation skipped: another process is generating")
            raise GenerationBusyError("Image generation locked by another process") from exc


async def generate_and_save_image(
    app: FastAPI,
    template_name: str | None = None,
    trigger: NotifyTrigger = "manual",
    *,
    on_demand: bool = False,
) -> dict[str, str]:
    """通过应用服务容器生成图片或等待已有任务。"""
    services: AppServices = app.state.services
    return await services.generator.generate(app, template_name, trigger, on_demand=on_demand)


def build_daily_data_payload(
    *,
    date_str: str,
    updated: str,
    updated_at: int,
    is_crazy_thursday: bool,
    images: dict[str, str],
    image_variants: dict[str, Any],
    template_data: dict[str, Any],
    raw_data: dict[str, Any],
) -> dict[str, Any]:
    """统一组装 DailyDataFile 字典结构，消除服务端与独立脚本之间的字段漂移。

    Args:
        date_str: 业务日期（YYYY-MM-DD）。
        updated: 展示时区格式化后的更新时间。
        updated_at: 13 位毫秒级时间戳。
        is_crazy_thursday: 是否为疯狂星期四。
        images: 模板名称到图片文件名的映射。
        image_variants: 模板名称到图片变体列表的映射。
        template_data: DataComputer 计算后的模板上下文字典。
        raw_data: 原始外部数据源字典。

    Returns:
        符合 ``DailyDataFile`` 校验契约的完整数据字典。
    """
    date_info = template_data.get("date")
    if not isinstance(date_info, dict):
        date_info = {}
    fun_content_raw = template_data.get("history")
    kfc_content_raw = template_data.get("kfc_content")
    freshness = template_data.get("data_freshness")
    if not isinstance(freshness, dict):
        freshness = {}

    fun_content: dict[str, str] | None = None
    if isinstance(fun_content_raw, dict) and fun_content_raw:
        title = str(fun_content_raw.get("title", ""))
        content_type = fun_content_raw.get("type")
        if not isinstance(content_type, str) or not content_type:
            content_type = "unknown"
            if "冷笑话" in title:
                content_type = "dad_joke"
            elif "一言" in title:
                content_type = "hitokoto"
            elif "段子" in title:
                content_type = "duanzi"
            elif "摸鱼" in title:
                content_type = "moyu_quote"
        fun_content = {
            "type": content_type,
            "title": title,
            "text": str(fun_content_raw.get("content", "")),
        }

    kfc_content = (
        kfc_content_raw.get("content")
        if isinstance(kfc_content_raw, dict) and kfc_content_raw
        else None
    )

    return {
        "date": date_str,
        "updated": updated,
        "updated_at": updated_at,
        "images": images,
        "image_variants": image_variants,
        "weekday": date_info.get("week_cn", ""),
        "lunar_date": date_info.get("lunar_date", ""),
        "is_crazy_thursday": is_crazy_thursday,
        "date_info": template_data.get("date"),
        "weekend": template_data.get("weekend"),
        "payday": template_data.get("payday"),
        "solar_term": template_data.get("solar_term"),
        "guide": template_data.get("guide"),
        "holidays": [
            {k: v for k, v in h.items() if k != "color"}
            for h in template_data.get("holidays", [])
            if isinstance(h, dict)
        ],
        "news_list": [
            item.get("text", "")
            for item in template_data.get("news_list", [])
            if isinstance(item, dict)
        ],
        "news_meta": template_data.get("news_meta"),
        "fun_content": fun_content,
        "kfc_content": kfc_content,
        "kfc_content_full": template_data.get("kfc_content"),
        "stock_indices": close_a_shares_on_holidays(
            raw_data.get("stock_indices"),
            raw_data.get("holidays"),
            datetime.fromtimestamp(updated_at / 1000, tz=timezone.utc),
        ),
        "gold_price": raw_data.get("gold_price"),
        "daily_english": template_data.get("daily_english"),
        "is_stale": bool(freshness.get("is_stale", False)),
        "source_date": freshness.get("source_date"),
        "stale_sources": list(freshness.get("stale_sources", [])),
    }


async def _update_data_file(
    data_dir: str,
    filename: str,
    template_data: dict[str, Any],
    raw_data: dict[str, Any],
    config: Any,
    template_name: str,
    now: datetime | None = None,
    image_variants: list[ImageVariant] | None = None,
    *,
    batch_images: dict[str, str] | None = None,
    batch_variants: dict[str, list[ImageVariant]] | None = None,
) -> dict[str, Any]:
    """合并最新图片与变体映射，经强类型校验后原子更新每日数据文件。

    Args:
        data_dir: 数据目录路径（如 "cache/data"）。
        filename: 单模板模式下的输出图片文件名。
        template_data: DataComputer 计算出的模板上下文。
        raw_data: 原始外部数据源字典。
        config: 应用配置（保留兼容签名）。
        template_name: 单模板模式下的模板名称。
        now: 本次生成的业务时间快照。
        image_variants: 单模板模式下的变体列表。
        batch_images: 多模板批量写入时的文件名映射（优先于单模板参数）。
        batch_variants: 多模板批量写入时的变体列表映射。

    Returns:
        校验并落盘后的完整每日数据字典。

    Raises:
        StorageError: 文件写入或校验失败。
    """

    if now is None:
        now = now_business()
    business_date = now.date()

    def _write_data() -> dict[str, Any]:
        """同步构建并原子写入业务日期的数据文件。"""
        dir_path = Path(data_dir)
        dir_path.mkdir(parents=True, exist_ok=True)

        data_file = dir_path / f"{business_date.isoformat()}.json"

        # updated/updated_at 取真实落盘时刻（展示时区）供 10s 防抖与前端展示；文件名和日历字段绑定业务快照 now，跨午夜渲染不串日
        written_at = datetime.now(get_display_timezone())
        updated_str = written_at.strftime("%Y/%m/%d %H:%M:%S")
        updated_at_ms = int(written_at.timestamp() * 1000)

        # 读取已有数据文件，合并图片映射
        existing_images: dict[str, str] = {}
        existing_variants: dict[str, list[ImageVariant]] = {}
        if data_file.exists():
            try:
                existing_data = DailyDataFile.load(data_file)
                existing_images.update(existing_data.images)
                existing_variants.update(existing_data.image_variants or {})
            except StorageError:
                pass

        if batch_images is not None:
            existing_images.update(batch_images)
            for batch_tname in batch_images:
                existing_variants[batch_tname] = (
                    (batch_variants.get(batch_tname) or [])
                    if batch_variants is not None
                    else []
                )
            if batch_variants is not None:
                for batch_tname, batch_vars in batch_variants.items():
                    existing_variants[batch_tname] = batch_vars or []
        else:
            existing_images[template_name] = filename
            existing_variants[template_name] = (
                (batch_variants.get(template_name) or [])
                if batch_variants is not None
                else (image_variants or [])
            )

        data = build_daily_data_payload(
            date_str=business_date.isoformat(),
            updated=updated_str,
            updated_at=updated_at_ms,
            is_crazy_thursday=now.weekday() == 3,
            images=existing_images,
            image_variants=existing_variants,
            template_data=template_data,
            raw_data=raw_data,
        )

        DailyDataFile.model_validate(data).save_atomic(data_file)
        return data

    return await run_in_thread_shielded(_write_data)
