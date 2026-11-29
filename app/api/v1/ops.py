"""运维操作 API 端点（API Key 鉴权保护）。"""

import asyncio
import hmac
import logging
from datetime import date, datetime, time
from pathlib import Path

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response

from app.core.errors import ErrorCode, StorageError, error_response, get_http_status
from app.core.services import AppServices
from app.models.schemas import DailyDataFile, TemplatePreviewRequest
from app.services.calendar import get_business_timezone, today_business
from app.services.generator import GenerationBusyError, generate_and_save_image
from app.services.preview_sample import cached_raw_data, sample_raw_data

router = APIRouter(prefix="/api/v1/ops", tags=["ops"])


class _UnauthorizedError(Exception):
    """鉴权失败内部异常。"""

    def __init__(self, message: str) -> None:
        """记录返回给调用方的鉴权失败提示。"""
        self.message = message
        super().__init__(message)


def _verify_api_key(request: Request) -> None:
    """校验 Authorization: Bearer <key> 请求头中的 API Key。"""
    config = request.app.state.config
    expected_key = config.ops.api_key

    if not expected_key:
        raise _UnauthorizedError("无效的 API Key")

    auth_header = request.headers.get("authorization", "")
    if not auth_header.startswith("Bearer "):
        raise _UnauthorizedError("无效的 API Key")

    token = auth_header[7:]
    if not hmac.compare_digest(token.encode("utf-8"), expected_key.encode("utf-8")):
        raise _UnauthorizedError("无效的 API Key")


def _auth_error_response(message: str) -> JSONResponse:
    """构造 401 未授权响应。"""
    return JSONResponse(
        content=error_response(ErrorCode.AUTH_UNAUTHORIZED, message),
        status_code=get_http_status(ErrorCode.AUTH_UNAUTHORIZED),
        headers={"Cache-Control": "no-store", "WWW-Authenticate": "Bearer"},
    )


@router.post("/templates/preview", summary="预览模板渲染效果", response_class=Response)
async def ops_template_preview(request: Request, body: TemplatePreviewRequest) -> Response:
    """使用本地缓存或离线样例渲染指定模板并直接返回 JPEG（不联网抓数、不改写正式缓存、不发通知）。"""
    try:
        _verify_api_key(request)
    except _UnauthorizedError as exc:
        return _auth_error_response(exc.message)

    config = request.app.state.config
    logger: logging.Logger = request.app.state.logger
    templates = await asyncio.to_thread(config.get_templates_config)
    if not any(item.name == body.template for item in templates.items):
        return JSONResponse(
            content=error_response(ErrorCode.API_TEMPLATE_NOT_FOUND, "模板不存在"),
            status_code=get_http_status(ErrorCode.API_TEMPLATE_NOT_FOUND),
            headers={"Cache-Control": "no-store"},
        )

    # 每个应用实例自持预览队列，与正式生成锁互不影响。
    lock: asyncio.Lock | None = getattr(request.app.state, "preview_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        request.app.state.preview_lock = lock
    try:
        await asyncio.wait_for(lock.acquire(), timeout=config.ops.preview_wait_timeout_sec)
    except TimeoutError:
        return JSONResponse(
            content=error_response(ErrorCode.GENERATION_BUSY, "模板预览繁忙，请稍后重试"),
            status_code=get_http_status(ErrorCode.GENERATION_BUSY),
            headers={"Retry-After": "2", "Cache-Control": "no-store"},
        )

    try:
        preview_date = date.fromisoformat(body.date) if body.date else today_business()
        now = datetime.combine(preview_date, time(hour=9), tzinfo=get_business_timezone())
        services: AppServices = request.app.state.services
        raw_data = (
            await asyncio.to_thread(cached_raw_data, services, now, logger)
            if body.data == "cached"
            else sample_raw_data(now)
        )
        data = services.data_computer.compute(raw_data, now=now)
        jpeg = await services.image_renderer.render_bytes(data, template_name=body.template)
        return Response(
            content=jpeg,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )
    except Exception as exc:
        logger.error("Template preview failed: %s", exc)
        return JSONResponse(
            content=error_response(ErrorCode.GENERATION_FAILED, "模板预览失败"),
            status_code=get_http_status(ErrorCode.GENERATION_FAILED),
            headers={"Cache-Control": "no-store"},
        )
    finally:
        lock.release()


@router.post("/generate", summary="手动触发全模板生成")
async def ops_generate(request: Request) -> JSONResponse:
    """手动触发一次全模板日历生成，等待落盘完成后返回生成结果汇总。"""
    logger = logging.getLogger("moyuren")

    try:
        _verify_api_key(request)
    except _UnauthorizedError as e:
        return _auth_error_response(e.message)

    try:
        results = await generate_and_save_image(request.app, trigger="manual")
        templates_config = await asyncio.to_thread(request.app.state.config.get_templates_config)
        total_templates = len(templates_config.items)
        data_dir = Path(request.app.state.config.paths.cache_dir) / "data"
        today_str = today_business().isoformat()
        data_file = data_dir / f"{today_str}.json"
        images: dict[str, str] = {}
        if data_file.exists():
            try:
                images = (await asyncio.to_thread(DailyDataFile.load, data_file)).images
            except StorageError:
                pass

        return JSONResponse(
            content={
                "data": {
                    "date": today_str,
                    "results": results,
                    "total_templates": total_templates,
                    "images": images,
                }
            },
            headers={"Cache-Control": "no-store"},
        )
    except GenerationBusyError:
        return JSONResponse(
            content=error_response(ErrorCode.GENERATION_BUSY, "图片正在生成中，请稍后重试"),
            status_code=get_http_status(ErrorCode.GENERATION_BUSY),
            headers={"Retry-After": "10", "Cache-Control": "no-store"},
        )
    except Exception as e:
        logger.error("Manual generation failed: %s", e)
        return JSONResponse(
            content=error_response(ErrorCode.GENERATION_FAILED, "图片生成失败"),
            status_code=get_http_status(ErrorCode.GENERATION_FAILED),
            headers={"Cache-Control": "no-store"},
        )


@router.post("/cache/clean", summary="手动清理过期缓存")
async def ops_cache_clean(
    request: Request,
    keep_days: int | None = Query(
        None, description="保留最近 N 天的缓存（正整数，默认使用 cache.retain_days）"
    ),
) -> JSONResponse:
    """清理过期数据、图片（含多格式/尺寸变体）与远程渲染资源缓存，并按单日配额裁剪旧图。"""
    logger = logging.getLogger("moyuren")

    try:
        _verify_api_key(request)
    except _UnauthorizedError as e:
        return _auth_error_response(e.message)

    if keep_days is not None and keep_days <= 0:
        return JSONResponse(
            content=error_response(ErrorCode.API_INVALID_PARAMETER, "keep_days 必须为正整数"),
            status_code=get_http_status(ErrorCode.API_INVALID_PARAMETER),
            headers={"Cache-Control": "no-store"},
        )

    try:
        services: AppServices = request.app.state.services
        cache_cleaner = services.cache_cleaner
        if keep_days is not None:
            result = await asyncio.to_thread(cache_cleaner.cleanup, retain_days=keep_days)
        else:
            result = await asyncio.to_thread(cache_cleaner.cleanup)

        return JSONResponse(content={"data": result}, headers={"Cache-Control": "no-store"})
    except Exception as e:
        logger.error("Cache cleanup failed: %s", e)
        return JSONResponse(
            content=error_response(ErrorCode.OPS_CACHE_CLEAN_FAILED, "缓存清理失败"),
            status_code=get_http_status(ErrorCode.OPS_CACHE_CLEAN_FAILED),
            headers={"Cache-Control": "no-store"},
        )
