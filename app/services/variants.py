"""从已渲染的源图片生成图片变体，支持单次解码与多尺寸多格式复用。"""

from collections import OrderedDict
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Literal

from PIL import Image

from app.core.config import TemplateRenderConfig
from app.core.errors import ErrorCode, RenderError
from app.core.fileutil import set_output_permissions
from app.models.schemas import ImageVariant

_WIDTH_CACHE_MAX = 256
_WIDTH_CACHE: OrderedDict[tuple[str, int, int], int] = OrderedDict()
_WIDTH_CACHE_LOCK = threading.Lock()


def _cache_put_width(source: Path, width: int) -> None:
    """将图片宽度按文件元数据写入有界内存缓存。"""
    try:
        st = source.stat()
    except OSError:
        return
    key = (str(source), st.st_mtime_ns, st.st_size)
    with _WIDTH_CACHE_LOCK:
        _WIDTH_CACHE[key] = width
        _WIDTH_CACHE.move_to_end(key)
        while len(_WIDTH_CACHE) > _WIDTH_CACHE_MAX:
            _WIDTH_CACHE.popitem(last=False)


def image_width(source: Path) -> int:
    """读取图片最终宽度，命中 stat 指纹缓存时避免重复解码文件头。"""
    try:
        st = source.stat()
        key = (str(source), st.st_mtime_ns, st.st_size)
        with _WIDTH_CACHE_LOCK:
            cached = _WIDTH_CACHE.get(key)
            if cached is not None:
                _WIDTH_CACHE.move_to_end(key)
                return cached
        with Image.open(source) as image:
            width = image.width
        with _WIDTH_CACHE_LOCK:
            _WIDTH_CACHE[key] = width
            _WIDTH_CACHE.move_to_end(key)
            while len(_WIDTH_CACHE) > _WIDTH_CACHE_MAX:
                _WIDTH_CACHE.popitem(last=False)
        return width
    except Exception as exc:
        raise RenderError("Failed to read source JPEG", ErrorCode.RENDER_SAVE_FAILED) from exc


def variant_filename(
    stem: str,
    original_width: int,
    format: Literal["jpeg", "webp"],
    width: int | None,
) -> tuple[str, int]:
    """根据原图词干与目标规格确定性推导变体文件名与最终宽度。"""
    final_width = original_width if width is None else min(width, original_width)
    suffix = "" if final_width == original_width else f"_w{final_width}"
    extension = "jpg" if format == "jpeg" else "webp"
    return f"{stem}{suffix}.{extension}", final_width


def _save_rgb_atomic(
    rgb_image: Image.Image,
    target: Path,
    format: Literal["jpeg", "webp"],
    config: TemplateRenderConfig,
) -> None:
    """将已清理元数据的 RGB 图像按目标格式编码、设置文件权限并原子落盘。"""
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target.parent,
            prefix=".variant_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
        if format == "jpeg":
            rgb_image.save(
                temporary,
                format="JPEG",
                quality=config.jpeg_quality,
                subsampling=0,
                optimize=True,
            )
        else:
            rgb_image.save(
                temporary,
                format="WEBP",
                quality=config.webp_quality,
            )
        set_output_permissions(temporary)
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def ensure_variant(
    source: Path,
    config: TemplateRenderConfig,
    format: Literal["jpeg", "webp"],
    width: int | None,
) -> ImageVariant:
    """原子写入单个缺失的图片变体；并发写入安全。"""
    try:
        with Image.open(source) as original:
            original_width, original_height = original.size
            _cache_put_width(source, original_width)
            name, final_width = variant_filename(source.stem, original_width, format, width)
            target = source.with_name(name)
            variant = ImageVariant(filename=target.name, format=format, width=final_width)
            if target.is_file():
                return variant

            # 新建 RGB 图像会丢弃 EXIF、ICC profile 等原图元数据。
            image = original.convert("RGB")
            try:
                if final_width != original_width:
                    resized = image.resize(
                        (
                            final_width,
                            max(1, round(original_height * final_width / original_width)),
                        ),
                        Image.Resampling.LANCZOS,
                    )
                    image.close()
                    image = resized
                image.info.clear()
                _save_rgb_atomic(image, target, format, config)
            finally:
                image.close()
            return variant
    except Exception as exc:
        raise RenderError(
            message=f"Failed to create {format} image variant at width {width}: {exc}",
            code=ErrorCode.RENDER_SAVE_FAILED,
        ) from exc


def generate_variants(
    source: Path,
    config: TemplateRenderConfig,
    logger: logging.Logger,
) -> list[ImageVariant]:
    """单次解码原图并按宽度复用一次 LANCZOS 缩放结果批量生成多格式变体。"""
    try:
        with Image.open(source) as original:
            original_width, original_height = original.size
            _cache_put_width(source, original_width)
            base_rgb = original.convert("RGB")
            base_rgb.info.clear()
    except Exception as exc:
        raise RenderError("Failed to read source JPEG", ErrorCode.RENDER_SAVE_FAILED) from exc

    try:
        variants = [ImageVariant(filename=source.name, format="jpeg", width=original_width)]

        # 1. 原尺寸变体直接复用已解码的 RGB 内存图像，零缩放零重解码
        for fmt in config.output_formats:
            if fmt == "jpeg":
                continue
            name, final_width = variant_filename(source.stem, original_width, fmt, None)
            target = source.with_name(name)
            try:
                if not target.is_file():
                    _save_rgb_atomic(base_rgb, target, fmt, config)
                variants.append(
                    ImageVariant(filename=target.name, format=fmt, width=final_width)
                )
            except Exception as exc:
                logger.warning(
                    "Image variant failed for %s (%s, width=%s): %s",
                    source.name,
                    fmt,
                    None,
                    RenderError(
                        message=f"Failed to create {fmt} image variant at width None: {exc}",
                        code=ErrorCode.RENDER_SAVE_FAILED,
                    ),
                )

        # 2. 筛选有效目标宽度，按降序每个宽度仅执行一次 LANCZOS 缩放并输出全部格式
        valid_widths: list[int] = []
        seen_widths: set[int] = set()
        for configured_width in config.output_widths:
            if configured_width >= original_width:
                logger.debug(
                    "Skipping variant width %d >= source width %d",
                    configured_width,
                    original_width,
                )
            elif configured_width not in seen_widths:
                seen_widths.add(configured_width)
                valid_widths.append(configured_width)

        for target_width in sorted(valid_widths, reverse=True):
            target_targets: list[tuple[Literal["jpeg", "webp"], Path, int]] = []
            need_resize = False
            for fmt in config.output_formats:
                name, final_width = variant_filename(
                    source.stem, original_width, fmt, target_width
                )
                target = source.with_name(name)
                if not target.is_file():
                    need_resize = True
                target_targets.append((fmt, target, final_width))

            resized_rgb: Image.Image | None = None
            try:
                if need_resize:
                    resized_rgb = base_rgb.resize(
                        (
                            target_width,
                            max(1, round(original_height * target_width / original_width)),
                        ),
                        Image.Resampling.LANCZOS,
                    )
                    resized_rgb.info.clear()

                for fmt, target, final_width in target_targets:
                    try:
                        if not target.is_file():
                            assert resized_rgb is not None
                            _save_rgb_atomic(resized_rgb, target, fmt, config)
                        variants.append(
                            ImageVariant(
                                filename=target.name, format=fmt, width=final_width
                            )
                        )
                    except Exception as exc:
                        logger.warning(
                            "Image variant failed for %s (%s, width=%s): %s",
                            source.name,
                            fmt,
                            target_width,
                            RenderError(
                                message=(
                                    f"Failed to create {fmt} image variant "
                                    f"at width {target_width}: {exc}"
                                ),
                                code=ErrorCode.RENDER_SAVE_FAILED,
                            ),
                        )
            finally:
                if resized_rgb is not None:
                    resized_rgb.close()

        return variants
    finally:
        base_rgb.close()
