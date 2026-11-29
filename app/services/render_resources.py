"""图片渲染辅助工具：图像编码、模板过滤器、远程资源流式校验与磁盘缓存。"""

import asyncio
import io
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from collections.abc import Callable
from urllib.parse import urljoin, urlparse

import httpx
from markupsafe import Markup, escape
from PIL import Image

from app.core.errors import RenderResourceRedirectError
from app.core.fileutil import set_output_permissions
from app.core.network import safe_exception_for_log

_CACHEABLE_RESOURCE_TYPES = {"stylesheet", "font"}
_CACHEABLE_HOST_SUFFIXES = (
    "fonts.googleapis.com",
    "fonts.googleapis.cn",
    "fonts.gstatic.com",
    "fonts.gstatic.cn",
)
_CONTENT_NEGOTIATION_HEADERS = ("user-agent", "accept")
_LOCAL_FONT_HOST = "fonts.moyuren.invalid"
_LOCAL_FONT_PATH = re.compile(r"/[A-Za-z0-9._-]+\.(woff2|css)")
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _encode_png_to_jpeg(png_bytes: bytes, quality: int) -> bytes:
    """将无损 PNG 截图编码为 4:4:4 色度采样 JPEG，消除彩色细小文字色散。"""
    with Image.open(io.BytesIO(png_bytes)) as img:
        rgb = img.convert("RGB")
        try:
            rgb.info.clear()
            buf = io.BytesIO()
            rgb.save(
                buf,
                format="JPEG",
                quality=quality,
                subsampling=0,
                optimize=True,
            )
            return buf.getvalue()
        finally:
            rgb.close()


@dataclass
class _CachedResource:
    """远程渲染资源的内存封装结果。

    Attributes:
        body: 资源字节内容（CSS 已完成相对路径改写）。
        content_type: 响应 MIME 类型。
        cache_state: 获取来源标记（cache hit / cache refresh / stale cache / direct fetch），仅供日志诊断。
    """

    body: bytes
    content_type: str
    cache_state: str


@dataclass
class _TrackedResource:
    """模板渲染期间仍在进行的 Playwright 请求。"""

    url: str
    resource_type: str
    started_at: float


@dataclass
class _FontRequests:
    """字体响应返回前，保持路由可中止。"""

    logger: logging.Logger
    stopped: bool = False
    pending: dict[Any, asyncio.Task[Any]] = field(default_factory=dict)

    async def abort_pending(self) -> None:
        """中止待完成的字体请求，并阻止后续字体获取。"""
        self.stopped = True
        pending = list(self.pending.items())
        self.pending.clear()
        for _, task in pending:
            task.cancel()
        await asyncio.gather(*(task for _, task in pending), return_exceptions=True)
        results = await asyncio.gather(
            *(route.abort() for route, _ in pending), return_exceptions=True
        )
        for result in results:
            if isinstance(result, Exception):
                self.logger.warning("Failed to abort font request: %s", safe_exception_for_log(result))


def format_datetime(value: str | datetime | int | float | None) -> str:
    """Jinja2 日期格式化过滤器：统一转为 "YYYY-MM-DD HH:MM"，空值或非法输入返回 "--"。

    支持 "YYYY/MM/DD HH:MM:SS"、ISO 8601 / RFC 3339 字符串（含 Z 后缀）、
    datetime 对象及 Unix 秒级时间戳（int/float，排除 bool）。
    """
    # 处理 None
    if value is None:
        return "--"

    # 处理 datetime 对象
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")

    # 处理数字（时间戳），排除 bool（bool 是 int 的子类）
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            dt = datetime.fromtimestamp(value)
            return dt.strftime("%Y-%m-%d %H:%M")
        except (ValueError, OSError):
            return "--"

    # 处理字符串
    if isinstance(value, str):
        if not value.strip():
            return "--"
        try:
            # 优先解析 YYYY/MM/DD HH:MM:SS 格式
            dt = datetime.strptime(value, "%Y/%m/%d %H:%M:%S")
            return dt.strftime("%Y-%m-%d %H:%M")
        except ValueError:
            pass
        try:
            # 处理表示 UTC 时区的 'Z' 后缀
            normalized = value.replace("Z", "+00:00") if value.endswith("Z") else value
            dt = datetime.fromisoformat(normalized)
            return dt.strftime("%Y-%m-%d %H:%M")
        except (ValueError, TypeError):
            return "--"

    # 其他类型
    return "--"


def nl2br(value: str | None) -> Markup:
    """将换行符转换为 HTML <br> 标签。

    Args:
        value: 含换行符的文本。

    Returns:
        含 <br> 标签的 Markup 对象，可安全输出为 HTML。
    """
    if not value:
        return Markup("")
    # 先转义 HTML 特殊字符，再将换行转为 <br>
    escaped = escape(str(value))
    return Markup(str(escaped).replace("\n", "<br>\n"))  # nosec B704 - 输入已转义


def is_allowed_resource_url(url: str, allowed_hosts: list[str]) -> bool:
    """判断渲染时是否允许访问该 HTTP(S) 资源主机。"""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    hostname = (parsed.hostname or "").lower()
    return any(
        hostname == allowed_host or hostname.endswith(f".{allowed_host}")
        for allowed_host in allowed_hosts
    )


def content_negotiation_headers(request: Any) -> dict[str, str] | None:
    """选择影响 CDN 响应内容形式的安全浏览器请求头。"""
    raw_headers = getattr(request, "headers", None)
    if not isinstance(raw_headers, dict):
        return None
    normalized = {str(key).lower(): str(value) for key, value in raw_headers.items()}
    selected = {
        name: normalized[name]
        for name in _CONTENT_NEGOTIATION_HEADERS
        if normalized.get(name)
    }
    return selected or None


def should_cache_resource(url: str, resource_type: str) -> bool:
    """判断远程资源是否应进入渲染资源缓存。"""
    if resource_type not in _CACHEABLE_RESOURCE_TYPES:
        return False
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    return any(
        hostname == suffix or hostname.endswith(f".{suffix}")
        for suffix in _CACHEABLE_HOST_SUFFIXES
    )


def guess_content_type(url: str) -> str:
    """根据 URL 扩展名或 Google Fonts 域名特征兜底推断 Content-Type。"""
    path = urlparse(url).path.lower()
    if path.endswith(".css") or "fonts.googleapis" in url:
        return "text/css; charset=utf-8"
    if path.endswith(".woff2"):
        return "font/woff2"
    if path.endswith(".woff"):
        return "font/woff"
    if path.endswith(".ttf"):
        return "font/ttf"
    return "application/octet-stream"


def sanitize_url_for_log(url: str) -> str:
    """生成适合日志输出的 URL 摘要，隐去查询参数。"""
    parsed = urlparse(url)
    hostname = parsed.hostname or "unknown"
    path = parsed.path or "/"
    return f"{hostname}{path}"


def resource_url_for_log(url: str) -> str:
    """格式化渲染资源 URL，保留可信字体 CSS 查询参数以便诊断。"""
    parsed = urlparse(url)
    sanitized = sanitize_url_for_log(url)
    hostname = (parsed.hostname or "").lower()
    if parsed.query and any(
        hostname == suffix or hostname.endswith(f".{suffix}")
        for suffix in _CACHEABLE_HOST_SUFFIXES
    ):
        return f"{sanitized}?{parsed.query[:240]}"
    return sanitized


def cached_resource_headers(ttl: int, resource_type: str, content_type: str) -> dict[str, str]:
    """构造缓存资源响应头；字体资源额外开放跨域头。"""
    headers = {"Cache-Control": f"public, max-age={ttl}"}
    if resource_type == "font" or content_type.lower().startswith("font/"):
        headers["Access-Control-Allow-Origin"] = "*"
    return headers


def read_cached_resource_body(body_path: Path) -> bytes | None:
    """读取缓存资源正文。"""
    try:
        return body_path.read_bytes()
    except OSError:
        return None


def read_cached_resource_meta(meta_path: Path) -> dict[str, Any] | None:
    """读取并校验缓存资源元数据。"""
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        if (
            not isinstance(data, dict)
            or "url" not in data
            or "content_type" not in data
            or "fetched_at" not in data
        ):
            return None
        data["fetched_at"] = float(data["fetched_at"])
        return data
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def write_cached_resource(
    cache_dir: Path,
    body_path: Path,
    meta_path: Path,
    url: str,
    content_type: str,
    body: bytes,
    fetched_at: float,
    logger: logging.Logger,
) -> None:
    """原子写入远程资源缓存正文和元数据。"""
    try:
        body_tmp = tempfile.NamedTemporaryFile(
            dir=cache_dir, suffix=".body.tmp", delete=False
        )
        try:
            body_tmp.write(body)
            body_tmp.flush()
            os.fsync(body_tmp.fileno())
            body_tmp.close()
            set_output_permissions(body_tmp.name)
            os.replace(body_tmp.name, str(body_path))
        except BaseException:
            body_tmp.close()
            os.unlink(body_tmp.name)
            raise

        meta_data = {
            "url": url,
            "content_type": content_type,
            "fetched_at": fetched_at,
            "stored_at": datetime.now(timezone.utc).isoformat(),
            "size": len(body),
        }
        meta_tmp = tempfile.NamedTemporaryFile(
            dir=cache_dir,
            suffix=".meta.tmp",
            delete=False,
            mode="w",
            encoding="utf-8",
        )
        try:
            meta_tmp.write(json.dumps(meta_data, ensure_ascii=False))
            meta_tmp.flush()
            os.fsync(meta_tmp.fileno())
            meta_tmp.close()
            set_output_permissions(meta_tmp.name)
            os.replace(meta_tmp.name, str(meta_path))
        except BaseException:
            meta_tmp.close()
            os.unlink(meta_tmp.name)
            raise
    except OSError as exc:
        logger.warning(
            "Failed to write render resource cache for %s: %s",
            sanitize_url_for_log(url),
            exc,
        )


def rewrite_css_urls(body: bytes, base_url: str, content_type: str) -> bytes:
    """将 CSS 中的相对 url() 地址改写为绝对地址。"""
    if "css" not in content_type.lower():
        return body
    try:
        css = body.decode("utf-8")
    except UnicodeDecodeError:
        return body

    def rewrite_match(match: Any) -> str:
        prefix = match.group(1)
        raw_url = match.group(2).strip()
        suffix = match.group(3)
        if raw_url.startswith(("data:", "http://", "https://")):
            return str(match.group(0))
        return f"{prefix}{urljoin(base_url, raw_url)}{suffix}"

    rewritten = re.sub(
        r"(url\(\s*['\"]?)([^)'\"\s]+?)(['\"]?\s*\))", rewrite_match, css
    )
    return rewritten.encode("utf-8")


async def stream_remote_resource(
    client: httpx.AsyncClient,
    *,
    url: str,
    timeout: float,
    request_headers: dict[str, str] | None,
    blocked_urls: set[str] | None,
    redirect_limit: int,
    max_size: int,
    explicit_stream_options: bool,
    is_allowed_fn: Callable[[str], bool],
    log_blocked_fn: Callable[[str, set[str]], None],
    logger: logging.Logger,
) -> tuple[str, bytes]:
    """在指定客户端上流式下载远程资源并逐跳校验重定向与体积上限。"""
    current_url = url
    stream_kwargs: dict[str, Any] = {"headers": request_headers}
    if explicit_stream_options:
        stream_kwargs["timeout"] = httpx.Timeout(timeout)
        stream_kwargs["follow_redirects"] = False
    for redirect_count in range(redirect_limit + 1):
        async with client.stream("GET", current_url, **stream_kwargs) as response:
            location = response.headers.get("location")
            if response.is_redirect and location:
                if redirect_count >= redirect_limit:
                    logger.warning(
                        "Render resource redirect limit exceeded: %s",
                        sanitize_url_for_log(current_url),
                    )
                    raise RenderResourceRedirectError(
                        "Render resource redirect limit exceeded"
                    )
                next_url = urljoin(current_url, location)
                if not is_allowed_fn(next_url):
                    log_blocked_fn(
                        next_url,
                        blocked_urls if blocked_urls is not None else set(),
                    )
                    raise RenderResourceRedirectError(
                        "Render resource redirect target blocked"
                    )
                current_url = next_url
                continue

            response.raise_for_status()
            content_type = response.headers.get("content-type") or guess_content_type(
                current_url
            )
            content_length = response.headers.get("content-length")
            if content_length is not None:
                try:
                    length = int(content_length)
                except ValueError:
                    pass
                else:
                    if length > max_size:
                        raise ValueError(
                            f"Remote resource too large: content-length {content_length} exceeds limit {max_size} bytes"
                        )

            chunks: list[bytes] = []
            total_size = 0
            async for chunk in response.aiter_bytes():
                total_size += len(chunk)
                if total_size > max_size:
                    raise ValueError(
                        f"Remote resource too large: exceeds limit {max_size} bytes"
                    )
                chunks.append(chunk)
            return content_type, b"".join(chunks)

    raise RenderResourceRedirectError("Render resource redirect limit exceeded")
