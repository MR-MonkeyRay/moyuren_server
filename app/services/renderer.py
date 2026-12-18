"""图片渲染服务模块。"""

import asyncio
import contextvars
import hashlib
import inspect
import json
import logging
import math
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from jinja2 import Environment, FileSystemLoader, TemplateError

from app.core.config import (
    TemplateItemConfig,
    TemplateRenderConfig,
    TemplatesConfig,
    ViewportConfig,
)
from app.core.errors import RenderError, RenderResourceRedirectError
from app.core.fileutil import set_output_permissions
from app.core.network import create_async_client, safe_exception_for_log
from app.services.browser import browser_manager
from app.services.calendar import now_business
from app.services.render_resources import (
    _CACHEABLE_HOST_SUFFIXES,
    _CACHEABLE_RESOURCE_TYPES,
    _CONTENT_NEGOTIATION_HEADERS,
    _LOCAL_FONT_HOST,
    _LOCAL_FONT_PATH,
    _PNG_MAGIC,
    _CachedResource,
    _encode_png_to_jpeg,
    _FontRequests,
    _TrackedResource,
    cached_resource_headers,
    content_negotiation_headers,
    format_datetime,
    guess_content_type,
    is_allowed_resource_url,
    nl2br,
    read_cached_resource_body,
    read_cached_resource_meta,
    resource_url_for_log,
    rewrite_css_urls,
    sanitize_url_for_log,
    should_cache_resource,
    stream_remote_resource,
    write_cached_resource,
)

_FONT_CLEANUP_TIMEOUT = 5.0

_active_render_degraded: contextvars.ContextVar[list[bool] | None] = contextvars.ContextVar(
    "active_render_degraded", default=None
)


class ImageRenderer:
    """复用浏览器渲染 HTML 模板并生成截图。"""

    MAX_VIEWPORT_HEIGHT = 4000  # 限制视口最大高度，避免内存和 CPU 问题
    # 计算页面可见元素实际内容底边高度（含 body 底部内边距、边框与外边距）
    _CONTENT_HEIGHT_SCRIPT = """() => {
        const body = document.body;
        if (!body) {
            return 0;
        }

        const visibleElements = Array.from(body.querySelectorAll("*"))
            .map(element => ({ element, rect: element.getBoundingClientRect() }))
            .filter(({ element, rect }) => {
                const style = getComputedStyle(element);
                return style.display !== "none" && (rect.width > 0 || rect.height > 0);
            });
        if (visibleElements.length === 0) {
            return 0;
        }

        const scrollY = window.scrollY;
        let contentBottom = -Infinity;
        for (const { element, rect } of visibleElements) {
            contentBottom = Math.max(contentBottom, rect.bottom + scrollY);
            if (element.parentElement === body) {
                const marginBottom = Number.parseFloat(getComputedStyle(element).marginBottom) || 0;
                contentBottom = Math.max(contentBottom, rect.bottom + scrollY + marginBottom);
            }
        }

        const bodyStyle = getComputedStyle(body);
        const paddingBottom = Number.parseFloat(bodyStyle.paddingBottom) || 0;
        const borderBottom = Number.parseFloat(bodyStyle.borderBottomWidth) || 0;
        const marginBottom = Number.parseFloat(bodyStyle.marginBottom) || 0;
        // Element rects use page coordinates, so body/child top margins are already
        // included. Bottom padding, borders, and collapsed outer margins need adding.
        return Math.ceil(contentBottom + paddingBottom + borderBottom + marginBottom);
    }"""

    def __init__(
        self,
        templates_config: TemplatesConfig,
        images_dir: str,
        render_config: TemplateRenderConfig,
        logger: logging.Logger,
        proxy_url: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        """初始化图片渲染器。

        Args:
            templates_config: 模板配置。
            images_dir: 生成图片的保存目录。
            render_config: 渲染配置，包含视口和画质设置。
            logger: 用于记录渲染状态的日志实例。
            proxy_url: 可选的远程渲染资源出站代理 URL。
            http_client: 可选的应用级共享异步 HTTP 客户端。
        """
        self.templates_config = templates_config
        self.images_dir = Path(images_dir)
        self.render_config = render_config
        self.logger = logger
        self._env_cache: dict[str, Environment] = {}
        self.resource_cache_dir = self.images_dir.parent / "render_resources"
        self._render_degraded: bool = False
        self._proxy_url = proxy_url
        self._http_client = http_client
        self.local_fonts_dir = Path(render_config.local_fonts_dir).resolve()
        self._local_font_cache: dict[str, bytes] = {}
        self._local_fonts_available = (self.local_fonts_dir / "fonts.css").is_file()
        if not self._local_fonts_available:
            self.logger.warning(
                "Local font bundle missing at %s; using configured remote/system font fallbacks",
                self.local_fonts_dir,
            )
        self.resource_cache_dir.mkdir(parents=True, exist_ok=True)

    def clear_local_font_cache(self) -> None:
        """清空本地子集字体的内存缓存并刷新可用状态，供字体包热替换后调用。"""
        self._local_font_cache.clear()
        self._local_fonts_available = (self.local_fonts_dir / "fonts.css").is_file()

    def _get_jinja_env(self, template_path: str) -> Environment:
        """获取或创建模板目录对应的 Jinja2 环境。"""
        template_dir = str(Path(template_path).parent)
        if template_dir not in self._env_cache:
            env = Environment(
                loader=FileSystemLoader(template_dir),
                autoescape=True,  # 启用自动转义，防止 XSS
                auto_reload=True,
            )
            env.filters["format_datetime"] = format_datetime
            env.filters["nl2br"] = nl2br  # 换行转 <br> 过滤器
            self._env_cache[template_dir] = env
        return self._env_cache[template_dir]

    async def render(
        self,
        data: dict[str, Any],
        template_name: str | None = None,
        *,
        now: datetime | None = None,
    ) -> str:
        """渲染 HTML 模板并生成截图。

        Args:
            data: 模板上下文数据。
            template_name: 要使用的模板名称。
            now: 可选的业务时间快照，用于输出文件名。

        Returns:
            生成的图片文件名（如 "moyuren_20260127_060001.jpg"）。

        Raises:
            RenderError: 模板渲染或截图生成失败。
        """
        if now is None:
            now = now_business()
        template_item = self.templates_config.get_template(template_name)
        render_start = time.monotonic()
        self.logger.info(
            "Rendering template '%s' from %s (viewport=%sx%s)",
            template_item.name,
            template_item.path,
            template_item.viewport.width,
            template_item.viewport.height,
        )

        self.images_dir.mkdir(parents=True, exist_ok=True)
        self.resource_cache_dir.mkdir(parents=True, exist_ok=True)
        degraded_box = [False]
        token = _active_render_degraded.set(degraded_box)
        try:
            image_bytes = await self._render_image_bytes(data, template_item)
        finally:
            _active_render_degraded.reset(token)

        # 原子落盘正式图片
        filename = self._generate_filename(template_item.name, now=now)
        self._write_file_atomic(filename, image_bytes)

        self.logger.info(
            "Successfully rendered image: %s (%s bytes, %.1fs)",
            filename,
            len(image_bytes),
            time.monotonic() - render_start,
        )
        if degraded_box[0]:
            self.logger.warning("Render completed with degraded stylesheet(s)")
        return filename

    async def render_bytes(
        self,
        data: dict[str, Any],
        template_name: str | None = None,
    ) -> bytes:
        """渲染模板并返回 JPEG 字节流（供预览使用，可读已有缓存但不落盘图片或新增资源缓存）。"""
        template_item = self.templates_config.get_template(template_name)
        render_start = time.monotonic()
        self.logger.info(
            "Rendering template preview '%s' from %s (viewport=%sx%s)",
            template_item.name,
            template_item.path,
            template_item.viewport.width,
            template_item.viewport.height,
        )
        degraded_box = [False]
        token = _active_render_degraded.set(degraded_box)
        try:
            image_bytes = await self._render_image_bytes(
                data, template_item, persist_resource_cache=False
            )
        finally:
            _active_render_degraded.reset(token)
        self.logger.info(
            "Successfully rendered template preview '%s' (%s bytes, %.1fs)",
            template_item.name,
            len(image_bytes),
            time.monotonic() - render_start,
        )
        if degraded_box[0]:
            self.logger.warning("Template preview completed with degraded stylesheet(s)")
        return image_bytes

    async def _render_image_bytes(
        self,
        data: dict[str, Any],
        template_item: TemplateItemConfig,
        *,
        persist_resource_cache: bool = True,
    ) -> bytes:
        """通过共享的 Playwright 截图流程渲染模板数据。"""
        degraded_box = _active_render_degraded.get()
        if degraded_box is not None:
            degraded_box[0] = False
        else:
            self._render_degraded = False
        html_content = self._render_template(data, template_item)
        self.logger.info(
            "Rendered HTML for '%s' (%s bytes)", template_item.name, len(html_content)
        )
        jpeg_quality = template_item.jpeg_quality or self.render_config.jpeg_quality
        device_scale_factor = (
            template_item.device_scale_factor or self.render_config.device_scale_factor
        )
        return await self._generate_screenshot(
            html_content,
            template_item.viewport,
            jpeg_quality,
            device_scale_factor,
            template_item.name,
            persist_resource_cache=persist_resource_cache,
        )

    def _render_template(
        self, data: dict[str, Any], template_item: TemplateItemConfig
    ) -> str:
        """使用提供的数据渲染 Jinja2 模板。

        Args:
            data: 模板上下文数据。
            template_item: 模板项配置。

        Returns:
            渲染后的 HTML 内容。

        Raises:
            RenderError: 模板渲染失败。
        """
        try:
            env = self._get_jinja_env(template_item.path)
            template_name = Path(template_item.path).name
            template = env.get_template(template_name)
            render_context = {
                **data,
                "use_china_cdn": self.render_config.use_china_cdn,
                "remote_font_fallback": self.render_config.remote_font_fallback,
                "show_kfc": template_item.show_kfc,
                "show_stock": template_item.show_stock,
                "show_daily_english": template_item.show_daily_english,
                "show_news": template_item.show_news,
            }
            return template.render(**render_context)
        except TemplateError as e:
            self.logger.error("Template rendering failed: %s", e)
            raise RenderError(
                message=f"Failed to render template: {e}",
            ) from e

    async def _generate_screenshot(
        self,
        html_content: str,
        viewport: ViewportConfig,
        jpeg_quality: int,
        device_scale_factor: int,
        template_name: str,
        *,
        persist_resource_cache: bool = True,
    ) -> bytes:
        """使用 Playwright 将 HTML 渲染为截图字节流。

        Args:
            html_content: 待渲染的完整 HTML 字符串。
            viewport: 初始视口宽高配置。
            jpeg_quality: 输出 JPEG 编码质量（1–100）。
            device_scale_factor: 设备像素缩放倍数。
            template_name: 模板名称，用于日志诊断。
            persist_resource_cache: 是否将新下载的远程资源写入磁盘缓存。

        Returns:
            编码后的截图字节内容。

        Raises:
            RenderError: 页面加载、视口测量或截图失败时抛出。
        """
        page = None
        font_requests: _FontRequests | None = None
        tracked_resources: dict[int, _TrackedResource] = {}
        timeout_sec = self.render_config.render_timeout_sec
        render_timeout = asyncio.timeout(timeout_sec)
        try:
            async with render_timeout:
                self.logger.info(
                    "Creating screenshot page for '%s' (scale=%s, quality=%s)",
                    template_name,
                    device_scale_factor,
                    jpeg_quality,
                )
                page = await browser_manager.create_page(
                    {
                        "width": viewport.width,
                        "height": viewport.height,
                        "device_scale_factor": device_scale_factor,
                    },
                    render_timeout=render_timeout,
                )
                tracked_resources = self._track_page_requests(page)
                font_requests = await self._install_resource_cache_routes(
                    page, persist_cache=persist_resource_cache
                )

                # 设置 HTML 内容时不等待网络空闲，避免远程字体/CDN 请求
                # 长时间占用网络，导致原本正常的渲染失败。
                set_content_start = time.monotonic()
                self.logger.info("Loading HTML into browser for '%s'", template_name)
                page_load_timeout_ms = self._timeout_ms(
                    self.render_config.page_load_timeout_sec
                )
                await page.set_content(
                    html_content,
                    wait_until="domcontentloaded",
                    timeout=page_load_timeout_ms,
                )
                ready = await self._wait_for_render_ready(
                    page, template_name, tracked_resources
                )
                if not ready:
                    await self._abort_font_requests(font_requests, template_name)
                self.logger.info(
                    "Browser content loaded for '%s' (%.1fs)",
                    template_name,
                    time.monotonic() - set_content_start,
                )

                async with asyncio.timeout(self.render_config.page_load_timeout_sec):
                    use_full_page = await self._fit_viewport_to_content(
                        page, viewport, template_name
                    )

                # 先截取无损 PNG，再经 Pillow 以 4:4:4 色度（subsampling=0）编码为高清 JPEG
                screenshot_start = time.monotonic()
                self.logger.info("Capturing screenshot for '%s'", template_name)
                raw_screenshot = await page.screenshot(
                    type="png",
                    full_page=use_full_page,
                    timeout=page_load_timeout_ms,
                )
                if raw_screenshot.startswith(_PNG_MAGIC):
                    screenshot_bytes = await asyncio.to_thread(
                        _encode_png_to_jpeg, raw_screenshot, jpeg_quality
                    )
                else:
                    screenshot_bytes = raw_screenshot
                self.logger.info(
                    "Screenshot captured for '%s' (%s bytes, %.1fs)",
                    template_name,
                    len(screenshot_bytes),
                    time.monotonic() - screenshot_start,
                )

                return screenshot_bytes

        except Exception as e:
            self._log_pending_render_resources(template_name, tracked_resources)
            if isinstance(e, TimeoutError) and render_timeout.expired():
                if page is not None:
                    browser_manager.mark_page_browser_disconnected(page)
                self.logger.error("Render timed out for '%s' after %ss", template_name, timeout_sec)
                raise RenderError(
                    message=f"Render timed out for '{template_name}' after {timeout_sec}s"
                ) from e
            # 部分超时异常没有文案，改用类型名以免日志为空
            detail = str(e) or type(e).__name__
            self.logger.error("Screenshot generation failed: %s", detail)
            raise RenderError(
                message=f"Failed to generate screenshot: {detail}",
            ) from e
        finally:
            if page is not None:
                try:
                    if font_requests is not None:
                        await self._abort_font_requests(font_requests, template_name)
                finally:
                    await browser_manager.release_page(page)

    async def _abort_font_requests(self, font_requests: _FontRequests, template_name: str) -> None:
        """限时中止未完成的字体请求；超时或报错只记录日志，不影响渲染结果与页面释放。"""
        try:
            await asyncio.wait_for(font_requests.abort_pending(), timeout=_FONT_CLEANUP_TIMEOUT)
        except Exception as e:
            self.logger.warning(
                "Failed to clean up font requests for '%s' within %ss: %s",
                template_name,
                _FONT_CLEANUP_TIMEOUT,
                safe_exception_for_log(e),
            )

    async def _fit_viewport_to_content(
        self, page: Any, viewport: ViewportConfig, template_name: str
    ) -> bool:
        """让视口适应渲染内容，并返回是否可安全截取整页。"""
        measured_height = self._valid_content_height(
            await page.evaluate(self._CONTENT_HEIGHT_SCRIPT)
        )
        if measured_height is None:
            return True

        use_full_page = measured_height <= self.MAX_VIEWPORT_HEIGHT
        target_height = min(measured_height, self.MAX_VIEWPORT_HEIGHT)
        if target_height == viewport.height:
            return use_full_page

        await self._set_viewport_height(
            page, viewport, template_name, viewport.height, target_height
        )

        # 视口变化可能让 100vh/min-height 和 flex 填充布局重新排版。
        # 布局稳定后再测量一次，让最终截图匹配新的布局尺寸。
        remeasured_height = self._valid_content_height(
            await page.evaluate(self._CONTENT_HEIGHT_SCRIPT)
        )
        if remeasured_height is None:
            remeasured_height = measured_height
        use_full_page = use_full_page and remeasured_height <= self.MAX_VIEWPORT_HEIGHT
        final_height = min(remeasured_height, self.MAX_VIEWPORT_HEIGHT)
        if final_height != target_height:
            await self._set_viewport_height(
                page, viewport, template_name, target_height, final_height
            )

        if not use_full_page:
            self.logger.error(
                "Screenshot truncated: content height %spx exceeds max %spx, output will be clipped",
                max(measured_height, remeasured_height),
                self.MAX_VIEWPORT_HEIGHT,
            )
        return use_full_page

    @staticmethod
    def _valid_content_height(value: Any) -> int | None:
        """校验并向上取整浏览器测得的内容高度；非有限正数时返回 None。"""
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
        ):
            return None
        return math.ceil(value)

    async def _set_viewport_height(
        self,
        page: Any,
        viewport: ViewportConfig,
        template_name: str,
        previous_height: int,
        content_height: int,
    ) -> None:
        """应用测量得到的视口高度，保留配置的宽度。"""
        self.logger.info(
            "Adjusting viewport for '%s' from %spx to %spx",
            template_name,
            previous_height,
            content_height,
        )
        await page.set_viewport_size(
            {"width": viewport.width, "height": content_height}
        )

    def _timeout_ms(self, timeout_sec: float) -> int:
        """将秒转换为 Playwright 使用的超时毫秒数。"""
        return max(1, int(timeout_sec * 1000))

    def _track_page_requests(self, page: Any) -> dict[int, _TrackedResource]:
        """跟踪进行中的页面请求，以便超时日志指出具体资源。"""
        tracked_resources: dict[int, _TrackedResource] = {}
        on = getattr(page, "on", None)
        if not callable(on) or inspect.iscoroutinefunction(on):
            return tracked_resources

        def remember_request(request: Any) -> None:
            tracked_resources[id(request)] = _TrackedResource(
                url=str(getattr(request, "url", "")),
                resource_type=str(getattr(request, "resource_type", "unknown")),
                started_at=time.monotonic(),
            )

        def forget_request(request: Any) -> None:
            tracked_resources.pop(id(request), None)

        def log_failed_request(request: Any) -> None:
            tracked = tracked_resources.pop(id(request), None)
            url = tracked.url if tracked else str(getattr(request, "url", ""))
            resource_type = (
                tracked.resource_type
                if tracked
                else str(getattr(request, "resource_type", "unknown"))
            )
            self.logger.warning(
                "Render resource request failed: %s %s",
                resource_type,
                self._resource_url_for_log(url),
            )

        try:
            on("request", remember_request)
            on("requestfinished", forget_request)
            on("requestfailed", log_failed_request)
        except Exception as e:
            self.logger.debug("Render resource request tracking disabled: %s", e)
            tracked_resources.clear()
        return tracked_resources

    def _log_pending_render_resources(
        self,
        template_name: str,
        tracked_resources: dict[int, _TrackedResource],
        limit: int = 8,
    ) -> None:
        """记录渲染超时或失败时仍未完成的资源请求。"""
        if not tracked_resources:
            return

        now = time.monotonic()
        pending = sorted(
            tracked_resources.values(),
            key=lambda item: item.started_at,
        )
        summary = "; ".join(
            f"{item.resource_type} {self._resource_url_for_log(item.url)} "
            f"({now - item.started_at:.1f}s)"
            for item in pending[:limit]
        )
        remaining = len(pending) - limit
        suffix = f"; +{remaining} more" if remaining > 0 else ""
        self.logger.warning(
            "Pending render resources for %s at timeout/failure: %s%s",
            template_name,
            summary,
            suffix,
        )

    async def _wait_for_render_ready(
        self,
        page: Any,
        template_name: str,
        tracked_resources: dict[int, _TrackedResource] | None = None,
    ) -> bool:
        """限时等待字体和布局回调，避免长时间阻塞渲染。"""
        timeout_ms = self._timeout_ms(self.render_config.font_ready_timeout_sec)
        host_timeout_sec = max(0.2, self.render_config.font_ready_timeout_sec + 2.0)
        try:
            async with asyncio.timeout(host_timeout_sec):
                result = await page.evaluate(
                    """async (timeoutMs) => {
                        const settleFrame = () => new Promise(resolve => {
                            requestAnimationFrame(() => requestAnimationFrame(resolve));
                        });
                        if (!document.fonts || !document.fonts.ready) {
                            await settleFrame();
                            return "unsupported";
                        }
                        const timeout = new Promise(resolve => {
                            setTimeout(() => resolve("timeout"), timeoutMs);
                        });
                        const status = await Promise.race([
                            document.fonts.ready.then(() => "ready").catch(() => "error"),
                            timeout,
                        ]);
                        await settleFrame();
                        return status;
                    }""",
                    timeout_ms,
                )
        except Exception as e:
            self.logger.warning("Render readiness wait skipped for %s: %s", template_name, e)
            if tracked_resources is not None:
                self._log_pending_render_resources(template_name, tracked_resources)
            return False

        if result == "timeout":
            self.logger.warning(
                "Font readiness wait timed out for %s after %.1fs; continuing with fallback fonts",
                template_name,
                self.render_config.font_ready_timeout_sec,
            )
            if tracked_resources is not None:
                self._log_pending_render_resources(template_name, tracked_resources)
        elif result == "error":
            self.logger.warning("Font readiness wait failed for %s; continuing", template_name)
        return result not in ("timeout", "error")

    async def _serve_local_font(self, route: Any) -> None:
        """通过虚拟源提供随包字体，不访问网络。"""
        parsed = urlparse(route.request.url)
        headers = {"Access-Control-Allow-Origin": "*"}
        if (
            route.request.method != "GET"
            or parsed.scheme.lower() not in {"http", "https"}
            or parsed.params
            or not _LOCAL_FONT_PATH.fullmatch(parsed.path)
            or not self._local_fonts_available
        ):
            await route.fulfill(status=404, headers=headers, body=b"")
            return

        name = parsed.path[1:]
        try:
            path = (self.local_fonts_dir / name).resolve()
            if not path.is_relative_to(self.local_fonts_dir):
                await route.fulfill(status=404, headers=headers, body=b"")
                return
            if name not in self._local_font_cache:
                self._local_font_cache[name] = path.read_bytes()
            body = self._local_font_cache[name]
        except (OSError, RuntimeError):
            await route.fulfill(status=404, headers=headers, body=b"")
            return

        await route.fulfill(
            status=200,
            content_type="font/woff2" if name.endswith(".woff2") else "text/css; charset=utf-8",
            headers=headers,
            body=body,
        )

    async def _install_resource_cache_routes(
        self, page: Any, *, persist_cache: bool = True
    ) -> _FontRequests:
        """保持字体请求可中止，并按需缓存远程资源。"""
        fonts = _FontRequests(logger=self.logger)
        blocked_urls: set[str] = set()
        captured_degraded_box = _active_render_degraded.get()
        cache_enabled = self.render_config.remote_resource_cache_enabled
        ttl = self.render_config.remote_resource_cache_ttl_sec
        timeout = self.render_config.remote_resource_timeout_sec
        if cache_enabled:
            self.logger.info(
                "Remote render resource cache enabled (dir=%s, ttl=%ss, timeout=%ss)",
                self.resource_cache_dir,
                ttl,
                timeout,
            )
        else:
            self.logger.info("Remote render resource cache disabled")

        async def handle_route(route: Any) -> None:
            """处理 Playwright 路由并优先使用远程资源缓存。

            Args:
                route: Playwright 路由对象，包含请求信息和响应控制方法。

            Side Effects:
                可能继续原请求、用缓存内容响应请求、返回空样式降级响应或中止请求；
                样式降级时会标记当前渲染为 degraded 并写入日志。
            """
            request = route.request
            url = request.url
            resource_type = getattr(request, "resource_type", "")
            parsed = urlparse(url)
            scheme = parsed.scheme.lower()
            if (parsed.hostname or "").lower() == _LOCAL_FONT_HOST:
                await self._serve_local_font(route)
                return
            if scheme in {"data", "blob"}:
                await route.continue_()
                return
            if not self._is_allowed_resource_url(url):
                self._log_blocked_resource(url, blocked_urls)
                await route.abort()
                return
            is_font = resource_type == "font"
            if is_font and fonts.stopped:
                await route.abort()
                return
            cacheable = cache_enabled and self._should_cache_resource(url, resource_type)
            async def fetch_resource() -> Any:
                """通过缓存获取资源，或保留浏览器请求设置直接获取。"""
                if not cacheable:
                    return await self._fetch_route_with_redirects(
                        route,
                        url,
                        blocked_urls,
                    )
                request_headers = self._content_negotiation_headers(request)
                try:
                    kwargs: dict[str, Any] = {
                        "ttl": ttl,
                        "timeout": timeout,
                        "request_headers": request_headers,
                        "blocked_urls": blocked_urls,
                    }
                    if not persist_cache:
                        kwargs["persist_cache"] = False
                    return await self._get_remote_resource(url, **kwargs)
                except ValueError:
                    # 超出大小限制，视为资源不可用
                    self.logger.warning(
                        "Render resource rejected (size limit exceeded): %s",
                        self._sanitize_url_for_log(url),
                    )
                    return None

            try:
                if is_font:
                    task = asyncio.create_task(fetch_resource())
                    fonts.pending[route] = task
                    try:
                        cached = await task
                    except asyncio.CancelledError:
                        if not fonts.stopped:
                            raise
                        return
                    finally:
                        fonts.pending.pop(route, None)
                    if fonts.stopped:
                        return
                else:
                    cached = await fetch_resource()
            except RenderResourceRedirectError:
                await route.abort()
                return
            except Exception as e:
                self.logger.warning(
                    "%s resource fetch failed: %s",
                    "Font" if is_font else "Render",
                    safe_exception_for_log(e),
                )
                await route.abort()
                return
            if cached is None and not cacheable:
                await route.abort()
                return
            if not cacheable:
                if isinstance(cached, _CachedResource):
                    await route.fulfill(
                        status=200,
                        content_type=cached.content_type,
                        headers=self._cached_resource_headers(
                            0, resource_type, cached.content_type
                        ),
                        body=cached.body,
                    )
                else:
                    await route.fulfill(response=cached)
                return
            if cached is not None:
                self.logger.info(
                    "Render resource %s: %s", cached.cache_state, self._sanitize_url_for_log(url)
                )
                await route.fulfill(
                    status=200,
                    content_type=cached.content_type,
                    headers=self._cached_resource_headers(
                        ttl, resource_type, cached.content_type
                    ),
                    body=cached.body,
                )
                return

            if resource_type == "stylesheet":
                self.logger.warning(
                    "Using empty stylesheet fallback for render resource: %s",
                    self._sanitize_url_for_log(url),
                )
                if captured_degraded_box is not None:
                    captured_degraded_box[0] = True
                active_box = _active_render_degraded.get()
                if active_box is not None:
                    active_box[0] = True
                if captured_degraded_box is None and active_box is None:
                    self._render_degraded = True
                await route.fulfill(
                    status=200,
                    content_type="text/css; charset=utf-8",
                    headers={"Cache-Control": "no-store"},
                    body=b"",
                )
                return

            self.logger.warning(
                "Aborting uncached render resource after fetch failure: %s",
                self._sanitize_url_for_log(url),
            )
            await route.abort()

        await page.route("**/*", handle_route)
        return fonts

    def _is_allowed_resource_url(self, url: str) -> bool:
        """判断渲染时是否允许访问该 HTTP(S) 资源主机。"""
        return is_allowed_resource_url(url, self.render_config.allowed_resource_hosts)

    def _log_blocked_resource(self, url: str, blocked_urls: set[str]) -> None:
        """同一渲染页面中，每个被拦截的资源 URL 只记录一次。"""
        if url in blocked_urls:
            return
        blocked_urls.add(url)
        self.logger.warning("Blocked render resource URL: %s", self._sanitize_url_for_log(url))

    async def _fetch_route_with_redirects(
        self,
        route: Any,
        url: str,
        blocked_urls: set[str],
    ) -> Any | None:
        """获取 Playwright 路由资源，并校验每个重定向目标。"""
        current_url = url
        timeout_ms = self._timeout_ms(self.render_config.page_load_timeout_sec)
        max_redirects = self.render_config.remote_resource_max_redirects
        for redirect_count in range(max_redirects + 1):
            response = await route.fetch(
                url=current_url,
                max_redirects=0,
                timeout=timeout_ms,
            )
            status = int(getattr(response, "status", 0))
            headers = getattr(response, "headers", {})
            location = headers.get("location") if isinstance(headers, dict) else None
            if status not in {301, 302, 303, 307, 308} or not location:
                return response
            if redirect_count >= max_redirects:
                self.logger.warning(
                    "Render resource redirect limit exceeded: %s",
                    self._sanitize_url_for_log(current_url),
                )
                return None
            next_url = urljoin(current_url, location)
            if not self._is_allowed_resource_url(next_url):
                self._log_blocked_resource(next_url, blocked_urls)
                return None
            if urlparse(next_url).scheme.lower() != urlparse(url).scheme.lower():
                try:
                    content_type, body = await self._fetch_remote_resource_async(
                        next_url,
                        self.render_config.page_load_timeout_sec,
                        request_headers=self._content_negotiation_headers(route.request),
                        blocked_urls=blocked_urls,
                        max_redirects=max_redirects - redirect_count - 1,
                    )
                except RenderResourceRedirectError:
                    return None
                return _CachedResource(
                    body=body,
                    content_type=content_type,
                    cache_state="direct fetch",
                )
            current_url = next_url
        return None

    def _content_negotiation_headers(self, request: Any) -> dict[str, str] | None:
        """选择影响 CDN 响应内容形式的安全浏览器请求头。"""
        return content_negotiation_headers(request)

    def _should_cache_resource(self, url: str, resource_type: str) -> bool:
        """判断远程资源是否应进入渲染资源缓存。"""
        return should_cache_resource(url, resource_type)

    async def _get_remote_resource(
        self,
        url: str,
        ttl: int,
        timeout: float,
        request_headers: dict[str, str] | None = None,
        blocked_urls: set[str] | None = None,
        persist_cache: bool = True,
    ) -> _CachedResource | None:
        """读取或刷新远程渲染资源缓存，刷新失败时自动回退旧缓存。

        Args:
            url: 远程资源 URL。
            ttl: 缓存有效期（秒）。
            timeout: 远程请求超时秒数。
            request_headers: 参与内容协商的白名单浏览器请求头。
            blocked_urls: 当前页面已记录过的被拦截 URL 集合，用于日志去重。
            persist_cache: 刷新成功后是否落盘保存（预览模式为 False）。

        Returns:
            封装后的资源对象；无可用缓存且拉取失败时返回 None。

        Raises:
            RenderResourceRedirectError: 目标或重定向域名不在白名单，或超出重定向次数上限且无旧缓存可回退。
            ValueError: 远程资源体积超限且无旧缓存可回退。
        """
        cache_identity = url
        if request_headers:
            cache_identity = json.dumps(
                {"url": url, "headers": request_headers},
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            )
        cache_key = hashlib.sha256(cache_identity.encode("utf-8")).hexdigest()
        body_path = self.resource_cache_dir / f"{cache_key}.body"
        meta_path = self.resource_cache_dir / f"{cache_key}.meta"
        now = time.time()

        cached_body = self._read_cached_resource_body(body_path)
        cached_meta = self._read_cached_resource_meta(meta_path)
        age = now - cached_meta["fetched_at"] if cached_meta else None
        if cached_body is not None and cached_meta and age is not None and age <= ttl:
            return _CachedResource(
                body=self._rewrite_css_urls(
                    cached_body, url, cached_meta["content_type"]
                ),
                content_type=cached_meta["content_type"],
                cache_state="cache hit",
            )

        try:
            content_type, body = await self._fetch_remote_resource_async(
                url,
                timeout,
                request_headers=request_headers,
                blocked_urls=blocked_urls,
            )
        except ValueError as e:
            if cached_body is not None and cached_meta:
                self.logger.warning(
                    "Render resource refresh exceeded size limit, using stale cache: %s (%s)",
                    self._sanitize_url_for_log(url),
                    safe_exception_for_log(e, url, self._proxy_url),
                )
                return _CachedResource(
                    body=self._rewrite_css_urls(
                        cached_body, url, cached_meta["content_type"]
                    ),
                    content_type=cached_meta["content_type"],
                    cache_state="stale cache",
                )
            raise
        except RenderResourceRedirectError:
            if cached_body is not None and cached_meta:
                return _CachedResource(
                    body=self._rewrite_css_urls(
                        cached_body, url, cached_meta["content_type"]
                    ),
                    content_type=cached_meta["content_type"],
                    cache_state="stale cache",
                )
            raise
        except (httpx.HTTPError, OSError) as e:
            if cached_body is not None and cached_meta:
                self.logger.warning(
                    "Render resource refresh failed, using stale cache: %s (%s)",
                    self._sanitize_url_for_log(url),
                    safe_exception_for_log(e, url, self._proxy_url),
                )
                return _CachedResource(
                    body=self._rewrite_css_urls(
                        cached_body, url, cached_meta["content_type"]
                    ),
                    content_type=cached_meta["content_type"],
                    cache_state="stale cache",
                )
            self.logger.warning(
                "Render resource fetch failed: %s (%s)",
                self._sanitize_url_for_log(url),
                safe_exception_for_log(e, url, self._proxy_url),
            )
            return None

        if persist_cache:
            self.resource_cache_dir.mkdir(parents=True, exist_ok=True)
            self._write_cached_resource(body_path, meta_path, url, content_type, body, now)
        return _CachedResource(
            body=self._rewrite_css_urls(body, url, content_type),
            content_type=content_type,
            cache_state="cache refresh",
        )

    async def _fetch_remote_resource_async(
        self,
        url: str,
        timeout: float,
        request_headers: dict[str, str] | None = None,
        blocked_urls: set[str] | None = None,
        max_redirects: int | None = None,
    ) -> tuple[str, bytes]:
        """流式下载远程渲染资源，逐跳校验主机白名单并限制响应体积。

        Args:
            url: 远程资源 URL。
            timeout: HTTP 请求超时秒数。
            request_headers: 参与内容协商的白名单浏览器请求头。
            blocked_urls: 当前页面已记录过的被拦截 URL 集合，用于日志去重。
            max_redirects: 最大允许重定向跳数；为 None 时使用全局配置。

        Returns:
            ``(content_type, body)`` 二元组。

        Raises:
            RenderResourceRedirectError: 初始或重定向 URL 不在白名单，或超出重定向次数上限。
            ValueError: Content-Length 或实际接收字节数超过体积上限。
            httpx.HTTPError: 远程请求失败或返回非 2xx 状态码。
            OSError: 底层网络读写异常。
        """
        max_size = self.render_config.remote_resource_max_size_kb * 1024
        if not self._is_allowed_resource_url(url):
            self._log_blocked_resource(
                url, blocked_urls if blocked_urls is not None else set()
            )
            raise RenderResourceRedirectError(
                "Render resource URL is not allowed"
            )
        redirect_limit = (
            self.render_config.remote_resource_max_redirects
            if max_redirects is None
            else max_redirects
        )
        if self._http_client is not None:
            return await self._stream_remote_resource(
                self._http_client,
                url=url,
                timeout=timeout,
                request_headers=request_headers,
                blocked_urls=blocked_urls,
                redirect_limit=redirect_limit,
                max_size=max_size,
                explicit_stream_options=True,
            )
        async with create_async_client(
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
            proxy_url=self._proxy_url,
        ) as client:
            return await self._stream_remote_resource(
                client,
                url=url,
                timeout=timeout,
                request_headers=request_headers,
                blocked_urls=blocked_urls,
                redirect_limit=redirect_limit,
                max_size=max_size,
                explicit_stream_options=False,
            )

    async def _stream_remote_resource(
        self,
        client: httpx.AsyncClient,
        *,
        url: str,
        timeout: float,
        request_headers: dict[str, str] | None,
        blocked_urls: set[str] | None,
        redirect_limit: int,
        max_size: int,
        explicit_stream_options: bool,
    ) -> tuple[str, bytes]:
        """委托流式下载并逐跳校验重定向与体积限制。"""
        return await stream_remote_resource(
            client,
            url=url,
            timeout=timeout,
            request_headers=request_headers,
            blocked_urls=blocked_urls,
            redirect_limit=redirect_limit,
            max_size=max_size,
            explicit_stream_options=explicit_stream_options,
            is_allowed_fn=self._is_allowed_resource_url,
            log_blocked_fn=self._log_blocked_resource,
            logger=self.logger,
        )

    def _cached_resource_headers(
        self, ttl: int, resource_type: str, content_type: str
    ) -> dict[str, str]:
        """构造缓存资源响应头。"""
        return cached_resource_headers(ttl, resource_type, content_type)

    def _read_cached_resource_body(self, body_path: Path) -> bytes | None:
        """读取缓存资源正文。"""
        return read_cached_resource_body(body_path)

    def _read_cached_resource_meta(self, meta_path: Path) -> dict[str, Any] | None:
        """读取并校验缓存资源元数据。"""
        return read_cached_resource_meta(meta_path)

    def _write_cached_resource(
        self,
        body_path: Path,
        meta_path: Path,
        url: str,
        content_type: str,
        body: bytes,
        fetched_at: float,
    ) -> None:
        """原子写入远程资源缓存正文和元数据。"""
        write_cached_resource(
            self.resource_cache_dir,
            body_path,
            meta_path,
            url,
            content_type,
            body,
            fetched_at,
            self.logger,
        )

    def _rewrite_css_urls(self, body: bytes, base_url: str, content_type: str) -> bytes:
        """将 CSS 中的相对 url() 地址改写为绝对地址。"""
        return rewrite_css_urls(body, base_url, content_type)

    def _guess_content_type(self, url: str) -> str:
        """根据 URL 路径推断远程资源 Content-Type。"""
        return guess_content_type(url)

    def _sanitize_url_for_log(self, url: str) -> str:
        """生成适合日志输出的 URL 摘要。"""
        return sanitize_url_for_log(url)

    def _resource_url_for_log(self, url: str) -> str:
        """格式化渲染资源 URL，保留字体 CSS 查询参数以便诊断。"""
        return resource_url_for_log(url)

    def _generate_filename(
        self, template_name: str, now: datetime | None = None
    ) -> str:
        """按模板名和秒级业务时间戳生成输出图片文件名。

        Args:
            template_name: 文件名中包含的模板名称。
            now: 可选的业务时间快照，用于输出文件名。

        Returns:
            格式为 "{template}_{timestamp}.jpg" 的文件名。
        """
        if now is None:
            now = now_business()
        timestamp = now.strftime("%Y%m%d_%H%M%S")
        return f"{template_name}_{timestamp}.jpg"

    def _write_file_atomic(self, filename: str, content: bytes) -> None:
        """通过临时文件加重命名的方式原子写入文件。

        Args:
            filename: 目标文件名。
            content: 要写入的内容。

        Raises:
            RenderError: 文件写入失败。
        """
        target_path = self.images_dir / filename

        try:
            # 在同一目录创建临时文件，确保重命名的原子性
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self.images_dir,
                prefix=f".{filename}",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_file.write(content)
                tmp_path = tmp_file.name

            # 原子重命名
            set_output_permissions(tmp_path)
            os.replace(tmp_path, target_path)

        except Exception as e:
            self.logger.error("Failed to write file %s: %s", filename, e)
            # 若临时文件存在则清理
            if "tmp_path" in locals() and Path(tmp_path).exists():
                Path(tmp_path).unlink(missing_ok=True)
            raise RenderError(
                message=f"Failed to write file {filename}: {e}",
            ) from e


__all__ = [
    "ImageRenderer",
    "_CACHEABLE_HOST_SUFFIXES",
    "_CACHEABLE_RESOURCE_TYPES",
    "_CONTENT_NEGOTIATION_HEADERS",
    "_LOCAL_FONT_HOST",
    "_LOCAL_FONT_PATH",
    "_PNG_MAGIC",
    "_CachedResource",
    "_FontRequests",
    "_TrackedResource",
    "_active_render_degraded",
    "_encode_png_to_jpeg",
    "format_datetime",
    "nl2br",
]
