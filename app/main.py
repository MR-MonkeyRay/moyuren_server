"""摸鱼日历 API 服务入口。"""

import asyncio
import logging
import os
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.routing import Mount

from app import __version__
from app.api.metrics import router as metrics_router
from app.api.v1.feed import router as feed_router
from app.api.v1.moyuren import router as moyuren_router
from app.api.v1.ops import router as ops_router
from app.api.v1.templates import router as templates_router
from app.core.bootstrap import (
    build_services,
    ensure_today_data,
    register_scheduled_jobs,
    warmup_daily_cache,
)
from app.core.config import load_config
from app.core.errors import (
    AppError,
    ErrorCode,
    GenerationBusyError,
    error_response,
    get_http_status,
)
from app.core.logging import setup_logging
from app.core.network import httpx_client_kwargs, safe_exception_for_log
from app.core.scheduler import TaskScheduler
from app.services.browser import browser_manager
from app.services.calendar import get_business_timezone, init_timezones, today_business
from app.services.generator import generate_and_save_image


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """管理应用生命周期：加载配置、挂载静态目录、启动定时调度与后台预热，并在停机时按序回收资源。"""
    app.state.startup_state = "starting"
    app.state.startup_started_at = datetime.now(timezone.utc)
    app.state.startup_completed_at = None

    config = load_config()
    app.state.config = config
    logger = setup_logging(config.logging, logger_name="moyuren")
    app.state.logger = logger
    logger.info("Starting Moyuren API...")
    logger.info("Configuration loaded successfully")
    logger.info("Logging initialized")

    browser_manager.configure(logger, proxy_url=config.network.proxy_url)
    app.state.browser_manager = browser_manager
    init_timezones(
        business_tz=config.timezone.business, display_tz=config.timezone.display
    )

    cache_dir = Path(config.paths.cache_dir)
    (cache_dir / "data").mkdir(parents=True, exist_ok=True)
    (cache_dir / "images").mkdir(parents=True, exist_ok=True)
    (cache_dir / "holidays").mkdir(parents=True, exist_ok=True)
    if config.logging.file.strip():
        Path(config.logging.file).parent.mkdir(parents=True, exist_ok=True)
    # app 为模块级单例，多次进出 lifespan（如测试切换 cache_dir）需先卸除旧 /static 挂载
    app.router.routes[:] = [
        route
        for route in app.router.routes
        if not (
            isinstance(route, Mount)
            and route.path == "/static"
            and getattr(route, "name", None) == "static"
        )
    ]
    app.mount(
        "/static", StaticFiles(directory=str(cache_dir / "images")), name="static"
    )

    http_client = httpx.AsyncClient(
        **httpx_client_kwargs(
            timeout=httpx.Timeout(30.0),
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
            proxy_url=config.network.proxy_url,
        )
    )
    app.state.http_client = http_client
    services = build_services(config, logger, http_client)
    app.state.services = services

    scheduler = TaskScheduler(config.scheduler, logger, timezone=get_business_timezone())

    raw_workers = os.environ.get("WEB_CONCURRENCY") or os.environ.get("UVICORN_WORKERS")
    if raw_workers and raw_workers.isdigit() and int(raw_workers) > 1:
        logger.warning(
            "Detected multi-worker deployment (workers=%s): each worker runs an in-process "
            "scheduler; file locks will deduplicate generation/notifications, but single-worker "
            "deployment is recommended.",
            raw_workers,
        )

    async def generate_image_task() -> None:
        """定时生成摸鱼日历图片。"""
        try:
            await generate_and_save_image(app, trigger="scheduled")
        except GenerationBusyError:
            logger.info("Scheduled image generation skipped (already in progress)")
        except Exception as exc:
            logger.error(
                "Image generation task failed: %s",
                safe_exception_for_log(exc, config.network.proxy_url),
            )

    register_scheduled_jobs(scheduler, config, generate_image_task, logger)
    scheduler.start()
    app.state.scheduler = scheduler
    logger.info("Scheduler started")

    async def startup() -> None:
        """后台预热日级数据源缓存，再校验或补生当日数据与图片。"""
        try:
            await warmup_daily_cache(services, config, logger)
            await ensure_today_data(app)
        except asyncio.CancelledError:
            logger.info("Startup task cancelled due to shutdown")
            raise
        except Exception as exc:
            app.state.startup_state = "failed"
            logger.error(
                "Startup task failed: %s",
                safe_exception_for_log(exc, config.network.proxy_url),
            )
        else:
            app.state.startup_state = "ready"
        finally:
            app.state.startup_completed_at = datetime.now(timezone.utc)

    # 放入后台执行以尽快开放端口响应 /healthz；冷启动完成前由 /readyz 返回 503 拦截业务流量
    app.state.startup_task = asyncio.create_task(startup())

    async def browser_warmup() -> None:
        """后台预初始化浏览器。"""
        try:
            await browser_manager.warmup()
        except asyncio.CancelledError:
            logger.info("Browser warmup cancelled due to shutdown")
            raise
        except Exception as exc:
            logger.warning(
                "Browser warmup failed: %s",
                safe_exception_for_log(exc, config.network.proxy_url),
            )

    app.state.browser_warmup_task = asyncio.create_task(browser_warmup())
    logger.info("Moyuren API started successfully")

    try:
        yield
    finally:
        logger.info("Shutting down Moyuren API...")
        # 1. 先取消启动与预热任务并停止调度器，阻断关闭窗口期间产生新的定时触发
        startup_task = app.state.startup_task
        if not startup_task.done():
            logger.info("Cancelling startup task...")
            startup_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await startup_task

        warmup_task = app.state.browser_warmup_task
        if not warmup_task.done():
            logger.info("Cancelling browser warmup task...")
            warmup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await warmup_task

        scheduler.shutdown()

        # 2. 排空正在运行的生成、通知与缓存清理后台任务
        try:
            await services.generator.shutdown()
        except Exception as exc:
            logger.warning(
                "Failed to shutdown image generator: %s", safe_exception_for_log(exc)
            )

        # 3. 关闭外部客户端与浏览器资源
        if services.notifier is not None:
            try:
                await services.notifier.close()
            except Exception as exc:
                logger.warning(
                    "Failed to close webhook notifier: %s",
                    safe_exception_for_log(exc),
                )
        if services.stock_index_service is not None:
            try:
                await services.stock_index_service.close()
            except Exception as exc:
                logger.warning(
                    "Failed to close stock index service: %s",
                    safe_exception_for_log(exc),
                )
        try:
            await browser_manager.shutdown()
        except Exception as exc:
            logger.warning(
                "Failed to shutdown browser manager: %s", safe_exception_for_log(exc)
            )
        try:
            await http_client.aclose()
        except Exception as exc:
            logger.warning(
                "Failed to close http client: %s", safe_exception_for_log(exc)
            )
        logger.info("Moyuren API stopped")


async def app_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """将 AppError 业务异常转换为标准 JSON 错误响应。"""
    if not isinstance(exc, AppError):
        raise exc
    return JSONResponse(
        status_code=get_http_status(exc.code),
        content=error_response(exc.code, exc.message),
        headers={"Cache-Control": "no-store"},
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """捕获未处理异常，记录脱敏日志并返回 500 标准错误响应。"""
    logger = getattr(request.app.state, "logger", None) or logging.getLogger("moyuren")
    proxy_url = getattr(
        getattr(getattr(request.app.state, "config", None), "network", None),
        "proxy_url",
        None,
    )
    logger.error(
        "Unhandled request error on %s %s: %s",
        request.method,
        request.url.path,
        safe_exception_for_log(exc, proxy_url),
    )
    return JSONResponse(
        status_code=get_http_status(ErrorCode.INTERNAL_ERROR),
        content=error_response(ErrorCode.INTERNAL_ERROR, "Internal server error"),
        headers={"Cache-Control": "no-store"},
    )


app = FastAPI(
    title="Moyuren API",
    description="摸鱼日历 API 服务",
    version=__version__,
    lifespan=lifespan,
)
app.add_exception_handler(AppError, app_error_handler)
app.add_exception_handler(Exception, unhandled_exception_handler)


@app.api_route("/healthz", methods=["GET", "HEAD"], summary="存活检查")
async def healthz() -> JSONResponse:
    """存活探针，固定返回 200 ok。"""
    return JSONResponse(
        content={"status": "ok"},
        headers={"Cache-Control": "no-store"},
    )


@app.api_route("/readyz", methods=["GET", "HEAD"], summary="就绪检查")
async def readyz(request: Request) -> JSONResponse:
    """就绪探针：冷启动未完成或缓存目录不可用时返回 503 not_ready；其余返回 200（全就绪为 ready，缺当日数据或浏览器未就绪为 degraded）。"""
    config = getattr(request.app.state, "config", None)
    startup_state = getattr(request.app.state, "startup_state", "starting")
    manager = getattr(request.app.state, "browser_manager", None)
    checks: dict[str, bool | str] = {
        "config": config is not None,
        "cache_dir": False,
        "startup": startup_state,
        "today_data": False,
        "browser": manager is not None and manager.is_ready,
    }
    if config is not None:
        try:
            cache_dir = Path(config.paths.cache_dir)
            checks["cache_dir"] = cache_dir.exists() and (cache_dir / "data").exists()
            checks["today_data"] = (
                cache_dir / "data" / f"{today_business().isoformat()}.json"
            ).is_file()
        except Exception:  # nosec B110 - 检查失败时 readyz 各项保持 False
            pass

    # 启动任务结束后即使预热失败也返回 200 degraded，避免外部数据源波动导致探针摘除实例，后续请求仍可按需生成自愈
    can_serve = checks["config"] and checks["cache_dir"] and startup_state != "starting"
    status = "ready" if checks["today_data"] and checks["browser"] else "degraded"
    return JSONResponse(
        content={"status": status if can_serve else "not_ready", "checks": checks},
        status_code=200 if can_serve else 503,
        headers={"Cache-Control": "no-store"},
    )


app.include_router(feed_router)
app.include_router(moyuren_router)
app.include_router(ops_router)
app.include_router(templates_router)
app.include_router(metrics_router)
