"""模板发现、渲染参数、主题、文本限制与发薪日配置子模块。"""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from app.core.config_sources import _normalize_hostname

_TEMPLATE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


class ViewportConfig(BaseModel):
    """模板渲染视口配置。"""

    model_config = ConfigDict(extra="forbid")

    width: int = 794
    height: int = 1123

    @field_validator("width", "height")
    @classmethod
    def validate_positive(cls, value: int) -> int:
        """校验视口尺寸为正数.

        Args:
            value: 视口宽度或高度.

        Returns:
            通过校验的尺寸值.

        Raises:
            ValueError: 尺寸小于等于 0 时抛出.
        """
        if value <= 0:
            raise ValueError("must be positive")
        return value


class TextLimitsConfig(BaseModel):
    """渲染和数据持久化前应用的外部文本长度限制。"""

    model_config = ConfigDict(extra="forbid")

    news_item: int = Field(default=120, gt=0, strict=True)
    news_items: int = Field(default=15, gt=0, strict=True)
    fun_content: int = Field(default=300, gt=0, strict=True)
    kfc_text: int = Field(default=300, gt=0, strict=True)
    daily_english_definition: int = Field(default=200, gt=0, strict=True)
    daily_english_translation: int = Field(default=200, gt=0, strict=True)
    holiday_name: int = Field(default=20, gt=0, strict=True)


# 按当前节气划分季节；节气当天即进入新的季节。
SOLAR_TERM_SEASONS: dict[str, str] = {
    **dict.fromkeys(("立春", "雨水", "惊蛰", "春分", "清明", "谷雨"), "spring"),
    **dict.fromkeys(("立夏", "小满", "芒种", "夏至", "小暑", "大暑"), "summer"),
    **dict.fromkeys(("立秋", "处暑", "白露", "秋分", "寒露", "霜降"), "autumn"),
    **dict.fromkeys(("立冬", "小雪", "大雪", "冬至", "小寒", "大寒"), "winter"),
}


class ThemesConfig(BaseModel):
    """节假日与节气季节主题选择配置，配色保存在模板 CSS 中。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    festival_themes: dict[str, str] = Field(default_factory=lambda: {
        "除夕": "spring_festival",
        "春节": "spring_festival",
        "元宵节": "spring_festival",
        "中秋节": "mid_autumn",
        "国庆节": "national_day",
    })
    season_themes: bool = True

    @field_validator("festival_themes")
    @classmethod
    def validate_theme_names(cls, value: dict[str, str]) -> dict[str, str]:
        """主题名直接用于 CSS 类名，仅允许小写字母、数字及下划线。"""
        if any(re.fullmatch(r"[a-z][a-z0-9_]*", name) is None for name in value.values()):
            raise ValueError("theme names must match ^[a-z][a-z0-9_]*$")
        return value


class PaydayConfig(BaseModel):
    """可选的每月发薪日倒计时配置。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    day_of_month: int = Field(default=15, ge=1, le=31, strict=True)
    shift_weekend: Literal["before", "after", "none"] = "before"


class TemplateRenderConfig(BaseModel):
    """全局模板渲染配置。"""

    model_config = ConfigDict(extra="forbid")

    device_scale_factor: int = 3
    jpeg_quality: int = 100
    max_concurrent_renders: int = Field(default=2, ge=1, le=8, strict=True)
    output_formats: list[Literal["jpeg", "webp"]] = ["jpeg"]
    output_widths: list[int] = Field(default_factory=list)
    webp_quality: int = Field(default=85, ge=1, le=100, strict=True)
    use_china_cdn: bool = True
    local_fonts_dir: str = "templates/fonts"
    remote_font_fallback: bool = True
    work_end_time: str = "18:00"
    remote_resource_cache_enabled: bool = True
    remote_resource_cache_ttl_sec: int = 7 * 24 * 60 * 60
    remote_resource_timeout_sec: float = 5.0
    page_load_timeout_sec: float = 10.0
    font_ready_timeout_sec: float = 2.0
    remote_resource_max_size_kb: int = 5120
    remote_resource_max_redirects: int = Field(default=5, ge=0, le=20, strict=True)
    allowed_resource_hosts: list[str] = Field(default_factory=lambda: [
        "fonts.googleapis.com",
        "fonts.googleapis.cn",
        "fonts.gstatic.com",
        "fonts.gstatic.cn",
    ])
    text_limits: TextLimitsConfig = Field(default_factory=TextLimitsConfig)
    themes: ThemesConfig = Field(default_factory=ThemesConfig)
    payday: PaydayConfig = Field(default_factory=PaydayConfig)

    @field_validator("output_formats")
    @classmethod
    def validate_output_formats(cls, value: list[Literal["jpeg", "webp"]]) -> list[Literal["jpeg", "webp"]]:
        """保留渲染原图 JPEG，禁止重复格式。"""
        if "jpeg" not in value or len(value) != len(set(value)):
            raise ValueError("output_formats must include jpeg and contain no duplicates")
        return value

    @field_validator("output_widths", mode="before")
    @classmethod
    def validate_output_widths(cls, value: object) -> object:
        """额外宽度使用最终图片的绝对像素，禁止重复和非正整数。"""
        if not isinstance(value, list) or any(type(width) is not int or width <= 0 for width in value):
            raise ValueError("output_widths must contain positive integers")
        if len(value) != len(set(value)):
            raise ValueError("output_widths must contain no duplicates")
        return value

    @field_validator("work_end_time")
    @classmethod
    def validate_work_end_time(cls, value: str) -> str:
        """校验下班时间，使用严格的 HH:MM 格式。"""
        if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
            raise ValueError("work_end_time must use HH:MM format")
        return value

    @field_validator("allowed_resource_hosts")
    @classmethod
    def validate_allowed_resource_hosts(cls, value: list[str]) -> list[str]:
        """校验渲染资源白名单，裸主机名同时允许其子域名。"""
        return [_normalize_hostname(hostname) for hostname in value]

    @field_validator("device_scale_factor")
    @classmethod
    def validate_scale_positive(cls, value: int) -> int:
        """校验渲染设备缩放因子为正数.

        Args:
            value: 设备缩放因子.

        Returns:
            通过校验的缩放因子.

        Raises:
            ValueError: 缩放因子小于等于 0 时抛出.
        """
        if value <= 0:
            raise ValueError("must be positive")
        return value

    @field_validator("jpeg_quality")
    @classmethod
    def validate_jpeg_quality(cls, value: int) -> int:
        """校验全局 JPEG 质量.

        Args:
            value: JPEG 质量值.

        Returns:
            通过校验的 JPEG 质量值.

        Raises:
            ValueError: 质量值不在 1 到 100 范围内时抛出.
        """
        if value <= 0 or value > 100:
            raise ValueError("jpeg_quality must be between 1 and 100")
        return value

    @field_validator("remote_resource_cache_ttl_sec")
    @classmethod
    def validate_remote_resource_cache_ttl(cls, value: int) -> int:
        """校验远程资源缓存 TTL.

        Args:
            value: 远程资源缓存有效期秒数.

        Returns:
            通过校验的 TTL 秒数.

        Raises:
            ValueError: TTL 小于等于 0 或超过一年时抛出.
        """
        if value <= 0:
            raise ValueError("remote_resource_cache_ttl_sec must be positive")
        if value > 365 * 24 * 60 * 60:
            raise ValueError(
                "remote_resource_cache_ttl_sec must not exceed 1 year (31536000 seconds)"
            )
        return value

    @field_validator("remote_resource_timeout_sec")
    @classmethod
    def validate_remote_resource_timeout(cls, value: float) -> float:
        """校验远程资源请求超时时间.

        Args:
            value: 超时时间秒数.

        Returns:
            通过校验的超时时间.

        Raises:
            ValueError: 超时时间小于等于 0 或超过 60 秒时抛出.
        """
        if value <= 0:
            raise ValueError("remote_resource_timeout_sec must be positive")
        if value > 60.0:
            raise ValueError("remote_resource_timeout_sec must not exceed 60.0 seconds")
        return value

    @field_validator("page_load_timeout_sec", "font_ready_timeout_sec")
    @classmethod
    def validate_render_timeout(cls, value: float, info: ValidationInfo) -> float:
        """校验浏览器渲染等待超时时间."""
        field_name = info.field_name
        if value <= 0:
            raise ValueError(f"{field_name} must be positive")
        if value > 60.0:
            raise ValueError(f"{field_name} must not exceed 60.0 seconds")
        return value

    @field_validator("remote_resource_max_size_kb")
    @classmethod
    def validate_remote_resource_max_size(cls, value: int) -> int:
        """校验远程资源最大体积.

        Args:
            value: 最大体积, 单位 KB.

        Returns:
            通过校验的最大体积.

        Raises:
            ValueError: 体积不在 1 到 51200 KB 范围内时抛出.
        """
        if value <= 0 or value > 51200:
            raise ValueError(
                "remote_resource_max_size_kb must be between 1 and 51200 (50MB)"
            )
        return value


class TemplateItemConfig(BaseModel):
    """单个模板配置。"""

    model_config = ConfigDict(extra="forbid")

    name: str
    path: str
    description: str | None = None
    viewport: ViewportConfig
    device_scale_factor: int | None = None
    jpeg_quality: int | None = None
    show_kfc: bool = True
    show_stock: bool = True
    show_daily_english: bool = True
    show_news: bool = True

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        """校验模板名称.

        Args:
            value: 模板名称.

        Returns:
            通过校验的模板名称.

        Raises:
            ValueError: 名称为空或包含非法字符时抛出.
        """
        if not value:
            raise ValueError("name cannot be empty")
        if not _TEMPLATE_NAME_PATTERN.match(value):
            raise ValueError(
                "name must contain only alphanumeric characters, underscores, and hyphens"
            )
        return value

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        """校验模板路径非空.

        Args:
            value: 模板文件路径.

        Returns:
            原始模板路径.

        Raises:
            ValueError: 路径为空时抛出.
        """
        if not value:
            raise ValueError("path cannot be empty")
        return value

    @field_validator("jpeg_quality")
    @classmethod
    def validate_jpeg_quality(cls, value: int | None) -> int | None:
        """校验单个模板的 JPEG 质量覆盖值.

        Args:
            value: 模板级 JPEG 质量值, 未设置时为 None.

        Returns:
            原始质量值或 None.

        Raises:
            ValueError: 质量值不在 1 到 100 范围内时抛出.
        """
        if value is None:
            return value
        if value <= 0 or value > 100:
            raise ValueError("jpeg_quality must be between 1 and 100")
        return value


class TemplatesConfig(BaseModel):
    """多模板配置。"""

    model_config = ConfigDict(extra="forbid")

    default: str | None = None
    dir: str = "templates"
    hot_reload: bool = True
    hot_reload_interval_sec: float = Field(default=5.0, gt=0, allow_inf_nan=False)
    config: TemplateRenderConfig = Field(default_factory=TemplateRenderConfig)
    items: list[TemplateItemConfig] = Field(default_factory=list, exclude=True)

    @field_validator("items")
    @classmethod
    def validate_items(
        cls, value: list[TemplateItemConfig]
    ) -> list[TemplateItemConfig]:
        """校验模板配置项名称唯一.

        Args:
            value: 模板配置项列表.

        Returns:
            原始模板配置项列表.

        Raises:
            ValueError: 存在重复模板名称时抛出.
        """
        names = [item.name for item in value]
        if len(set(names)) != len(names):
            raise ValueError("template names must be unique")
        return value

    def get_template(self, name: str | None = None) -> TemplateItemConfig:
        """按名称获取模板配置.

        Args:
            name: 指定模板名称. 未提供时使用 default, 再退回第一个模板.

        Returns:
            匹配到的模板配置项.

        Raises:
            ValueError: 模板列表为空或目标模板不存在时抛出.
        """
        if not self.items:
            raise ValueError("templates.items cannot be empty")
        resolved_name = name or self.default or self.items[0].name
        for item in self.items:
            if item.name == resolved_name:
                return item
        raise ValueError(f"Template not found: {resolved_name}")
