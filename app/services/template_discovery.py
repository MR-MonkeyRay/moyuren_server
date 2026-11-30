"""模板自动发现服务模块。"""

import logging
import re
from html.parser import HTMLParser
from pathlib import Path

from app.core.config import TemplateItemConfig, TemplateRenderConfig, ViewportConfig

logger = logging.getLogger(__name__)

# 合法模板文件名模式
_TEMPLATE_FILENAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]+\.html$")

_READ_LIMIT = 16384  # 仅读取模板前 16,384 个字符，避免解析完整大文件


class _MetaParser(HTMLParser):
    """解析 HTML <head> 段中的 moyuren:* meta 标签。"""

    def __init__(self) -> None:
        """初始化 meta 标签解析器。

        Side Effects:
            初始化解析结果容器和 head 区域状态标记。
        """
        super().__init__()
        self.meta_data: dict[str, str] = {}
        self.in_head = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """处理 HTML 起始标签并记录 moyuren meta 数据。

        Args:
            tag: 起始标签名。
            attrs: 标签属性列表。

        Side Effects:
            进入 head 标签时更新解析状态；遇到 moyuren:* meta 标签时写入 meta_data。
        """
        if tag.lower() == "head":
            self.in_head = True
        elif tag.lower() == "meta" and self.in_head:
            attrs_dict = dict(attrs)
            name = attrs_dict.get("name")
            content = attrs_dict.get("content")
            if name is None or content is None:
                return
            if name.lower().startswith("moyuren:"):
                key = name[8:].lower()  # 去掉 "moyuren:" 前缀
                self.meta_data[key] = content

    def handle_endtag(self, tag: str) -> None:
        """处理 HTML 结束标签。

        Args:
            tag: 结束标签名。

        Side Effects:
            离开 head 标签时更新解析状态。
        """
        if tag.lower() == "head":
            self.in_head = False


class TemplateDiscovery:
    """扫描 templates 目录，解析 HTML meta 标签，返回 TemplateItemConfig 列表。"""

    def fingerprint(self, templates_dir: str) -> tuple[tuple[str, int, int], ...]:
        """返回 HTML 模板文件名、纳秒 mtime 和大小组成的稳定目录指纹。"""
        dir_path = Path(templates_dir).resolve()
        if not dir_path.is_dir():
            raise ValueError(f"Templates directory not found: {templates_dir}")
        entries: list[tuple[str, int, int]] = []
        for html_file in sorted(dir_path.glob("*.html")):
            stat = html_file.stat()
            entries.append((html_file.name, stat.st_mtime_ns, stat.st_size))
        return tuple(entries)

    def discover(
        self,
        templates_dir: str,
        global_config: TemplateRenderConfig,
        *,
        strict: bool = False,
    ) -> list[TemplateItemConfig]:
        """扫描模板目录并解析各 HTML 的 meta 配置。

        Args:
            templates_dir: 模板目录路径。
            global_config: 全局渲染配置，作为未声明 meta 字段时的回退值。
            strict: 是否启用严格模式；为 True 时任一模板编码、配置或读取出错即抛出异常，
                为 False 时记录告警并跳过异常模板。

        Returns:
            按 ``*.html`` 文件名字典序排列的 ``TemplateItemConfig`` 列表。

        Raises:
            ValueError: 目录不存在、无有效模板，或 ``strict=True`` 时模板编码/配置非法。
            OSError: ``strict=True`` 时读取模板文件失败。
        """
        # 规范化为绝对路径
        dir_path = Path(templates_dir).resolve()
        if not dir_path.is_dir():
            raise ValueError(f"Templates directory not found: {templates_dir}")

        items: list[TemplateItemConfig] = []

        for html_file in sorted(dir_path.glob("*.html")):
            filename = html_file.name

            # 跳过不合法文件名
            if not _TEMPLATE_FILENAME_PATTERN.match(filename):
                logger.warning("Skipping template with invalid filename: %s", filename)
                continue

            try:
                meta = self._parse_meta(html_file)
                item = self._build_item(html_file, meta, global_config)
                items.append(item)
                logger.info("Discovered template: %s (%s)", item.name, html_file)
            except UnicodeDecodeError as e:
                if strict:
                    raise ValueError(f"Invalid template {filename}: encoding error") from e
                logger.warning("Skipping template %s: encoding error - %s", filename, e)
                continue
            except ValueError as e:
                if strict:
                    raise ValueError(f"Invalid template {filename}: {e}") from e
                logger.warning("Skipping template %s: configuration error - %s", filename, e)
                continue
            except OSError as e:
                if strict:
                    raise
                logger.warning("Skipping template %s: file read error - %s", filename, e)
                continue
            except Exception:
                if strict:
                    raise
                logger.exception("Skipping template %s: unexpected error", filename)
                continue

        if not items:
            raise ValueError(f"No valid templates found in: {templates_dir}")

        return items

    def _parse_meta(self, html_path: Path) -> dict[str, str]:
        """读取模板前 16,384 个字符，提取 <head> 内的 moyuren:* meta 标签。"""
        with open(html_path, encoding="utf-8") as f:
            content = f.read(_READ_LIMIT)
        parser = _MetaParser()
        parser.feed(content)
        return parser.meta_data

    def _parse_bool(self, value: str, field_name: str) -> bool:
        """严格解析布尔值，仅接受 true/false（大小写不敏感）。

        Args:
            value: 待解析的字符串
            field_name: 字段名（用于错误提示）

        Returns:
            布尔值

        Raises:
            ValueError: 值不是 true 或 false
        """
        lower_value = value.lower()
        if lower_value == "true":
            return True
        elif lower_value == "false":
            return False
        else:
            raise ValueError(f"Invalid boolean value for {field_name}: '{value}' (must be 'true' or 'false')")

    def _build_item(
        self, html_path: Path, meta: dict[str, str], global_config: TemplateRenderConfig
    ) -> TemplateItemConfig:
        """构建 TemplateItemConfig，优先级：meta > global_config > ViewportConfig 默认值。"""
        name = html_path.stem  # 文件名去掉 .html 后缀

        # viewport: meta > ViewportConfig 默认值
        default_viewport = ViewportConfig()
        viewport_width = int(meta.get("viewport-width", str(default_viewport.width)))
        viewport_height = int(meta.get("viewport-height", str(default_viewport.height)))

        # device_scale_factor：meta 优先于 global_config
        dsf_str = meta.get("device-scale-factor")
        device_scale_factor = int(dsf_str) if dsf_str is not None else global_config.device_scale_factor

        # jpeg_quality：meta 优先于 global_config
        jq_str = meta.get("jpeg-quality")
        jpeg_quality = int(jq_str) if jq_str is not None else global_config.jpeg_quality

        # 模块展示开关：meta 优先，未声明时默认均为 true（严格校验布尔字面量）
        show_kfc = self._parse_bool(meta.get("show-kfc", "true"), "show-kfc")
        show_stock = self._parse_bool(meta.get("show-stock", "true"), "show-stock")
        show_daily_english = self._parse_bool(meta.get("show-daily-english", "true"), "show-daily-english")
        show_news = self._parse_bool(meta.get("show-news", "true"), "show-news")

        return TemplateItemConfig(
            name=name,
            path=str(html_path),
            description=meta.get("description", "").strip()[:200] or None,
            viewport=ViewportConfig(width=viewport_width, height=viewport_height),
            device_scale_factor=device_scale_factor,
            jpeg_quality=jpeg_quality,
            show_kfc=show_kfc,
            show_stock=show_stock,
            show_daily_english=show_daily_english,
            show_news=show_news,
        )
