"""模板渲染、主题切换、文本截断与发薪日配置模型。"""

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
        """要求视口宽高均为正整数。"""
        if value <= 0:
            raise ValueError("must be positive")
        return value


class TextLimitsConfig(BaseModel):
    """渲染与每日 JSON 落盘共用的外部文本长度上限（截断省略号计入长度）。"""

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
    generation_failure_cooldown_sec: int = Field(default=60, ge=0, le=3600, strict=True)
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
    render_timeout_sec: float = Field(default=60.0, gt=0, le=300, allow_inf_nan=False)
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
        """校验额外输出宽度（最终像素值）：须为不重复的正整数列表。"""
        # 用 type(width) is not int 排除 bool（Python 中 bool 是 int 子类）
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
        """校验并归一化白名单裸域名（不支持 *. 通配符；渲染时自动放行该域名及其子域名）。"""
        return [_normalize_hostname(hostname) for hostname in value]

    @field_validator("device_scale_factor")
    @classmethod
    def validate_scale_positive(cls, value: int) -> int:
        """要求设备缩放因子为正整数。"""
        if value <= 0:
            raise ValueError("must be positive")
        return value

    @field_validator("jpeg_quality")
    @classmethod
    def validate_jpeg_quality(cls, value: int) -> int:
        """要求全局 JPEG 质量在 1–100 之间。"""
        if value <= 0 or value > 100:
            raise ValueError("jpeg_quality must be between 1 and 100")
        return value

    @field_validator("remote_resource_cache_ttl_sec")
    @classmethod
    def validate_remote_resource_cache_ttl(cls, value: int) -> int:
        """要求远程资源缓存 TTL 在 1 秒至 1 年（31536000 秒）之间。"""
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
        """要求远程资源请求超时在 (0, 60] 秒之间。"""
        if value <= 0:
            raise ValueError("remote_resource_timeout_sec must be positive")
        if value > 60.0:
            raise ValueError("remote_resource_timeout_sec must not exceed 60.0 seconds")
        return value

    @field_validator("page_load_timeout_sec", "font_ready_timeout_sec")
    @classmethod
    def validate_render_timeout(cls, value: float, info: ValidationInfo) -> float:
        """要求页面加载与字体等待超时均在 (0, 60] 秒之间。"""
        field_name = info.field_name
        if value <= 0:
            raise ValueError(f"{field_name} must be positive")
        if value > 60.0:
            raise ValueError(f"{field_name} must not exceed 60.0 seconds")
        return value

    @field_validator("remote_resource_max_size_kb")
    @classmethod
    def validate_remote_resource_max_size(cls, value: int) -> int:
        """要求单个远程资源体积上限在 1–51200 KB（50 MB）之间。"""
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
        """要求模板名非空，且仅含字母、数字、下划线或连字符。"""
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
        """要求模板文件路径非空。"""
        if not value:
            raise ValueError("path cannot be empty")
        return value

    @field_validator("jpeg_quality")
    @classmethod
    def validate_jpeg_quality(cls, value: int | None) -> int | None:
        """要求模板级 JPEG 质量覆盖值（非 None 时）在 1–100 之间。"""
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
    # 运行期由 TemplateDiscovery 扫描目录填充，序列化导出配置时排除
    items: list[TemplateItemConfig] = Field(default_factory=list, exclude=True)

    @field_validator("items")
    @classmethod
    def validate_items(
        cls, value: list[TemplateItemConfig]
    ) -> list[TemplateItemConfig]:
        """要求模板名称不重复。"""
        names = [item.name for item in value]
        if len(set(names)) != len(names):
            raise ValueError("template names must be unique")
        return value

    def get_template(self, name: str | None = None) -> TemplateItemConfig:
        """按名称查找模板配置；未传 name 时依次回退至 default 和首个模板。

        Raises:
            ValueError: items 为空或目标模板不存在。
        """
        if not self.items:
            raise ValueError("templates.items cannot be empty")
        resolved_name = name or self.default or self.items[0].name
        for item in self.items:
            if item.name == resolved_name:
                return item
        raise ValueError(f"Template not found: {resolved_name}")
