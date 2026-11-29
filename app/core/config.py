"""配置管理模块。"""

import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar, cast
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

# 合法模板名仅允许字母、数字、下划线和连字符
_TEMPLATE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
_FUN_CONTENT_ENDPOINT_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
_DAILY_TIME_PATTERN = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_UTC_OFFSET_PATTERN = re.compile(r"^UTC([+-])(\d{1,2})(?::(\d{2}))?$", re.IGNORECASE)
_STOCK_INDEX_SECID_PATTERN = re.compile(r"^\d+\.[A-Za-z0-9]+$")
_HOST_LABEL_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _normalize_hostname(value: str) -> str:
    """归一化裸主机名，拒绝 URL、端口、通配符与空标签。"""
    hostname = value.strip().lower()
    if len(hostname) > 253 or not all(
        _HOST_LABEL_PATTERN.fullmatch(label) for label in hostname.split(".")
    ):
        raise ValueError("must be a bare hostname without scheme, port or path")
    return hostname


class ServerConfig(BaseModel):
    """服务器配置。"""

    model_config = ConfigDict(extra="forbid")

    host: str
    port: int
    base_domain: str


class PathsConfig(BaseModel):
    """路径配置。"""

    model_config = ConfigDict(extra="forbid")

    cache_dir: str = "cache"


class SchedulerConfig(BaseModel):
    """调度器配置。"""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["daily", "hourly"] = "daily"
    daily_times: list[str] = Field(default_factory=lambda: ["06:00"])
    minute_of_hour: int = 0

    @field_validator("daily_times")
    @classmethod
    def validate_daily_times(cls, value: list[str]) -> list[str]:
        """校验每日调度时间列表.

        Args:
            value: 配置中的 HH:MM 时间字符串列表.

        Returns:
            去除首尾空白后的时间字符串列表.

        Raises:
            ValueError: 任一时间不符合 HH:MM 格式时抛出.
        """
        if not value:
            return value
        normalized: list[str] = []
        for time_str in value:
            item = time_str.strip()
            if not _DAILY_TIME_PATTERN.match(item):
                raise ValueError(f"Invalid time format: {item}, expected HH:MM")
            normalized.append(item)
        return normalized

    @field_validator("minute_of_hour")
    @classmethod
    def validate_minute_of_hour(cls, value: int) -> int:
        """校验小时调度的分钟值.

        Args:
            value: 每小时触发任务的分钟数.

        Returns:
            通过校验的分钟数.

        Raises:
            ValueError: 分钟数不在 0 到 59 范围内时抛出.
        """
        if value < 0 or value > 59:
            raise ValueError("minute_of_hour must be between 0 and 59")
        return value

    @model_validator(mode="after")
    def validate_mode_specific(self) -> "SchedulerConfig":
        """校验调度模式相关的必填配置.

        Returns:
            当前调度配置实例.

        Raises:
            ValueError: daily 模式下未配置 daily_times 时抛出.
        """
        if self.mode == "daily" and not self.daily_times:
            raise ValueError("daily_times cannot be empty when mode is daily")
        return self


class CacheConfig(BaseModel):
    """输出缓存配置。"""

    model_config = ConfigDict(extra="forbid")

    retain_days: int = 30
    max_images_per_template_per_day: int = 3

    @field_validator("retain_days")
    @classmethod
    def validate_retain_days(cls, value: int) -> int:
        """校验缓存保留天数.

        Args:
            value: 缓存保留天数.

        Returns:
            通过校验的保留天数.

        Raises:
            ValueError: 保留天数小于等于 0 时抛出.
        """
        if value <= 0:
            raise ValueError("retain_days must be positive")
        return value

    @field_validator("max_images_per_template_per_day")
    @classmethod
    def validate_max_images_per_template_per_day(cls, value: int) -> int:
        """校验每个模板每天保留的最大图片数.

        Args:
            value: 每个模板每天保留的最大图片数.

        Returns:
            通过校验的最大图片数.

        Raises:
            ValueError: 最大图片数小于 1 时抛出.
        """
        if value < 1:
            raise ValueError("max_images_per_template_per_day must be at least 1")
        return value


class OpsConfig(BaseModel):
    """运维配置。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    api_key: str = ""
    preview_wait_timeout_sec: float = Field(default=2.0, gt=0, allow_inf_nan=False)


# ---------------------------------------------------------------------------
# 数据源 — 可辨识联合类型
# ---------------------------------------------------------------------------


class NetworkConfig(BaseModel):
    """全局网络配置。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    ghproxy_urls: list[str] = Field(default_factory=list)
    proxy_url: str | None = None

    @field_validator("ghproxy_urls")
    @classmethod
    def validate_ghproxy_urls(cls, value: list[str]) -> list[str]:
        """过滤并返回合法的 GitHub 代理地址.

        Args:
            value: 配置中的代理 URL 列表.

        Returns:
            仅包含 http 或 https 且不带 query/fragment 的 URL 列表.

        Side Effects:
            对被跳过的非法 URL 写入 warning 日志.
        """
        from app.core.network import redact_url

        valid_urls: list[str] = []
        for url in value:
            if not url.startswith(("http://", "https://")):
                logging.getLogger(__name__).warning(
                    "Invalid ghproxy_url '%s': must start with http:// or https://, skipping",
                    redact_url(url),
                )
                continue
            if "?" in url or "#" in url:
                logging.getLogger(__name__).warning(
                    "Invalid ghproxy_url '%s': query/fragment not allowed, skipping", redact_url(url)
                )
                continue
            valid_urls.append(url)
        return valid_urls

    @field_validator("proxy_url")
    @classmethod
    def validate_proxy_url(cls, value: str | None) -> str | None:
        """校验可选的出站代理 URL。"""
        from app.core.network import normalize_proxy_url, playwright_proxy_config

        normalized_proxy_url = normalize_proxy_url(value)
        playwright_proxy_config(normalized_proxy_url)
        return normalized_proxy_url


class InstancesConfig(BaseModel):
    """60s 公共实例的全局配置.

    60s 主域名（60s.viki.moe）对数据中心/海外出口 IP 会返回 Cloudflare 403，
    新闻、趣味内容、疯狂星期四、金价等数据源在主源不可用时切换到公共实例。
    实例清单对所有 60s 数据源共享，因此在此统一配置。
    """

    model_config = ConfigDict(extra="forbid")

    list_url: str | None = None
    urls: list[str] | None = None
    allowlist: list[str] | None = None

    @field_validator("allowlist")
    @classmethod
    def validate_allowlist(cls, value: list[str] | None) -> list[str] | None:
        """校验发现实例白名单；*.suffix 仅匹配子域名，不含 suffix 本身。"""
        if value is None:
            return None
        normalized: list[str] = []
        for entry in value:
            pattern = entry.strip().lower()
            if pattern.startswith("*."):
                normalized.append("*." + _normalize_hostname(pattern[2:]))
            else:
                normalized.append(_normalize_hostname(pattern))
        return normalized

    @field_validator("urls")
    @classmethod
    def validate_urls(cls, value: list[str] | None) -> list[str] | None:
        """归一化实例基地址列表.

        Args:
            value: 实例基地址列表，例如 ``["https://60s.crystelf.top"]``.

        Returns:
            去掉末尾斜杠与空项后的列表；未配置时返回 None.
        """
        if value is None:
            return None
        normalized = [item.strip().rstrip("/") for item in value if item.strip()]
        return normalized or None


class DataSourceBase(BaseModel):
    """所有数据源的基础模型。"""

    model_config = ConfigDict(extra="forbid")

    type: str
    timeout_sec: int = 10
    enabled: bool = True

    @field_validator("timeout_sec")
    @classmethod
    def validate_timeout(cls, value: int) -> int:
        """校验数据源请求超时时间.

        Args:
            value: 超时时间秒数.

        Returns:
            通过校验的超时时间.

        Raises:
            ValueError: 超时时间小于等于 0 时抛出.
        """
        if value <= 0:
            raise ValueError("timeout_sec must be positive")
        return value


class NewsSource(DataSourceBase):
    """新闻数据源配置。"""

    type: Literal["news"] = "news"
    url: str
    params: dict[str, Any] | None = None

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        """校验新闻数据源 URL 非空.

        Args:
            value: 新闻数据源 URL.

        Returns:
            原始 URL 字符串.

        Raises:
            ValueError: URL 为空时抛出.
        """
        if not value:
            raise ValueError("url cannot be empty")
        return value


class FunContentEndpoint(BaseModel):
    """趣味内容 API 端点配置。"""

    model_config = ConfigDict(extra="forbid")

    name: str
    url: str
    data_path: str
    display_title: str

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        """校验趣味内容端点名称.

        Args:
            value: 端点名称.

        Returns:
            通过校验的端点名称.

        Raises:
            ValueError: 名称不符合小写字母开头的标识符格式时抛出.
        """
        if not _FUN_CONTENT_ENDPOINT_NAME_PATTERN.match(value):
            raise ValueError("name must match pattern ^[a-z][a-z0-9_]*$")
        return value

    @field_validator("url", "data_path", "display_title")
    @classmethod
    def validate_non_empty(cls, value: str) -> str:
        """校验趣味内容端点字符串字段非空.

        Args:
            value: URL, 数据路径或展示标题.

        Returns:
            原始字符串值.

        Raises:
            ValueError: 字符串为空时抛出.
        """
        if not value:
            raise ValueError("cannot be empty")
        return value


class FunContentSource(DataSourceBase):
    """趣味内容数据源配置。"""

    type: Literal["fun_content"] = "fun_content"
    endpoints: list[FunContentEndpoint]

    @field_validator("endpoints")
    @classmethod
    def validate_endpoints(
        cls, value: list[FunContentEndpoint]
    ) -> list[FunContentEndpoint]:
        """校验趣味内容端点列表非空.

        Args:
            value: 趣味内容端点配置列表.

        Returns:
            原始端点配置列表.

        Raises:
            ValueError: 列表为空时抛出.
        """
        if not value:
            raise ValueError("endpoints cannot be empty")
        return value


class CrazyThursdaySource(DataSourceBase):
    """KFC 疯狂星期四数据源配置。"""

    type: Literal["crazy_thursday"] = "crazy_thursday"
    url: str

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        """校验疯狂星期四数据源 URL 非空.

        Args:
            value: 疯狂星期四数据源 URL.

        Returns:
            原始 URL 字符串.

        Raises:
            ValueError: URL 为空时抛出.
        """
        if not value:
            raise ValueError("url cannot be empty")
        return value


class HolidaySource(DataSourceBase):
    """节假日数据源配置。"""

    type: Literal["holiday"] = "holiday"


class SQLiteBackendConfig(BaseModel):
    """SQLite 词典后端配置。"""

    model_config = ConfigDict(extra="forbid")

    type: Literal["sqlite"] = "sqlite"
    db_path: str = "ecdict/stardict.db"
    download_url: str = "https://github.com/skywind3000/ECDICT/releases/download/1.0.28/ecdict-sqlite-28.zip"
    checksum_sha256: str = ""

    def resolve_db_path(self, cache_dir: str | Path) -> Path:
        """解析绝对数据库路径或相对于缓存根目录的路径.

        Args:
            cache_dir: 配置中的缓存根目录.

        Returns:
            绝对数据库路径，或基于缓存根目录的相对路径.
        """
        db_path = Path(self.db_path)
        if db_path.is_absolute():
            return db_path
        return Path(cache_dir) / db_path


class DailyEnglishSource(DataSourceBase):
    """每日英语单词数据源配置。"""

    type: Literal["daily_english"] = "daily_english"
    enabled: bool = True
    word_api_url: str = "https://random-word-api.herokuapp.com/word"
    difficulty_range: list[int] = Field(default_factory=lambda: [3, 5])
    max_retries: int = 10
    api_failure_threshold: int = 3
    backend: SQLiteBackendConfig = Field(default_factory=SQLiteBackendConfig)

    @field_validator("difficulty_range")
    @classmethod
    def validate_difficulty_range(cls, value: list[int]) -> list[int]:
        """校验每日英文单词难度范围.

        Args:
            value: 包含最小和最大难度的整数列表.

        Returns:
            原始难度范围列表.

        Raises:
            ValueError: 列表长度不是 2 或范围不满足 1 <= min <= max <= 5 时抛出.
        """
        if len(value) != 2:
            raise ValueError("difficulty_range must have exactly 2 elements")
        if not (1 <= value[0] <= value[1] <= 5):
            raise ValueError("difficulty_range must satisfy 1 <= min <= max <= 5")
        return value

    @field_validator("word_api_url")
    @classmethod
    def validate_word_api_url(cls, value: str) -> str:
        """校验随机单词 API 地址.

        Args:
            value: 单词 API URL.

        Returns:
            原始 URL 字符串.

        Raises:
            ValueError: URL 不以 http:// 或 https:// 开头时抛出.
        """
        if not value.startswith(("http://", "https://")):
            raise ValueError("word_api_url must start with http:// or https://")
        return value

    @field_validator("max_retries")
    @classmethod
    def validate_max_retries(cls, value: int) -> int:
        """校验单词获取最大重试次数.

        Args:
            value: 最大重试次数.

        Returns:
            通过校验的重试次数.

        Raises:
            ValueError: 重试次数小于等于 0 时抛出.
        """
        if value <= 0:
            raise ValueError("max_retries must be positive")
        return value

    @field_validator("api_failure_threshold")
    @classmethod
    def validate_api_failure_threshold(cls, value: int) -> int:
        """校验 API 失败阈值.

        Args:
            value: 连续失败阈值.

        Returns:
            通过校验的失败阈值.

        Raises:
            ValueError: 阈值小于 1 时抛出.
        """
        if value < 1:
            raise ValueError("api_failure_threshold must be >= 1")
        return value


class StockIndexItem(BaseModel):
    """规范化的股票指数配置项。"""

    model_config = ConfigDict(extra="forbid")

    secid: str
    code: str = ""
    name: str
    market: str

    @model_validator(mode="before")
    @classmethod
    def derive_code(cls, data: Any) -> Any:
        """校验 secid 格式并派生指数代码.

        Args:
            data: Pydantic 传入的原始配置数据.

        Returns:
            包含派生 code 字段的配置数据.

        Raises:
            ValueError: secid 格式不符合要求时抛出.
        """
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        secid = normalized.get("secid")
        if not isinstance(secid, str) or not _STOCK_INDEX_SECID_PATTERN.fullmatch(secid):
            raise ValueError(
                "secid must match '<market_prefix>.<code>' "
                "using only letters and digits"
            )
        normalized["code"] = secid.split(".", 1)[1]
        return normalized


class StockIndexSource(DataSourceBase):
    """股票指数数据源配置。"""

    type: Literal["stock_index"] = "stock_index"
    quote_url: str
    secids: list[StockIndexItem] = Field(min_length=1)
    market_timezones: dict[str, str]
    cache_ttl_sec: int = 60

    @field_validator("quote_url")
    @classmethod
    def validate_quote_url(cls, value: str) -> str:
        """校验股票指数行情 URL 非空.

        Args:
            value: 行情接口 URL.

        Returns:
            原始 URL 字符串.

        Raises:
            ValueError: URL 为空时抛出.
        """
        if not value:
            raise ValueError("quote_url cannot be empty")
        return value

    @field_validator("market_timezones")
    @classmethod
    def validate_market_timezones(cls, value: dict[str, str]) -> dict[str, str]:
        """校验市场时区映射非空.

        Args:
            value: 市场代码到时区名称的映射.

        Returns:
            原始市场时区映射.

        Raises:
            ValueError: 映射为空时抛出.
        """
        if not value:
            raise ValueError("market_timezones cannot be empty")
        return value

    @model_validator(mode="after")
    def validate_stock_indices(self) -> "StockIndexSource":
        """校验指数代码唯一且市场已配置时区.

        Returns:
            通过校验的数据源配置.

        Raises:
            ValueError: 指数代码重复或市场缺少时区配置时抛出.
        """
        seen_codes: set[str] = set()
        for item in self.secids:
            if item.code in seen_codes:
                raise ValueError(f"duplicate stock index code: {item.code}")
            seen_codes.add(item.code)
            if item.market not in self.market_timezones:
                raise ValueError(
                    f"stock index market '{item.market}' must be a key "
                    "of market_timezones"
                )
        return self

    @field_validator("cache_ttl_sec")
    @classmethod
    def validate_cache_ttl(cls, value: int) -> int:
        """校验股票指数缓存 TTL.

        Args:
            value: 缓存有效期秒数.

        Returns:
            通过校验的 TTL 秒数.

        Raises:
            ValueError: TTL 小于等于 0 时抛出.
        """
        if value <= 0:
            raise ValueError("cache_ttl_sec must be positive")
        return value


class GoldPriceSource(DataSourceBase):
    """金价数据源配置。"""

    type: Literal["gold_price"] = "gold_price"
    url: str

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        """校验金价数据源 URL.

        Args:
            value: 金价数据源 URL.

        Returns:
            原始 URL 字符串.

        Raises:
            ValueError: URL 为空或不以 http:// 或 https:// 开头时抛出.
        """
        if not value:
            raise ValueError("url cannot be empty")
        if not value.startswith(("http://", "https://")):
            raise ValueError("url must start with http:// or https://")
        return value


DataSource = Annotated[
    NewsSource
    | FunContentSource
    | CrazyThursdaySource
    | HolidaySource
    | StockIndexSource
    | GoldPriceSource
    | DailyEnglishSource,
    Field(discriminator="type"),
]


# ---------------------------------------------------------------------------
# 模板
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# 日志 / 时区
# ---------------------------------------------------------------------------


class LoggingConfig(BaseModel):
    """日志配置。"""

    model_config = ConfigDict(extra="forbid")

    level: str = "INFO"
    file: str = ""
    max_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    backup_count: int = Field(default=5, ge=0)

    @field_validator("level")
    @classmethod
    def validate_level(cls, value: str) -> str:
        """校验并规范化日志级别.

        Args:
            value: 配置中的日志级别.

        Returns:
            大写形式的日志级别.

        Raises:
            ValueError: 日志级别不在允许集合内时抛出.
        """
        valid_levels = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if value.upper() not in valid_levels:
            raise ValueError(f"must be one of {valid_levels}")
        return value.upper()


class TimezoneConfig(BaseModel):
    """时区配置。"""

    model_config = ConfigDict(extra="forbid")

    business: str = "Asia/Shanghai"
    display: str = "local"

    @field_validator("business", "display")
    @classmethod
    def validate_timezone(cls, value: str, info: ValidationInfo) -> str:
        """校验业务时区和展示时区配置.

        Args:
            value: 时区名称, UTC 偏移量或 display 字段允许的 local.
            info: Pydantic 字段校验上下文.

        Returns:
            通过校验的时区配置值.

        Raises:
            ValueError: 时区名称或 UTC 偏移量非法时抛出.
        """
        if value.lower() == "local":
            if info.field_name == "display":
                return "local"
            raise ValueError(
                f"Field '{info.field_name}' does not accept 'local' value, must be a specific timezone name"
            )

        from zoneinfo import ZoneInfo

        try:
            ZoneInfo(value)
            return value
        except Exception:  # nosec B110 - 有意回退到 UTC 偏移量解析
            pass

        match = _UTC_OFFSET_PATTERN.match(value)
        if match:
            hours = int(match.group(2))
            minutes = int(match.group(3) or 0)
            if hours > 14 or minutes > 59 or (hours == 14 and minutes > 0):
                raise ValueError(
                    f"Invalid timezone offset: {value} (hours must be 0-14, minutes 0-59)"
                )
            return value

        raise ValueError(f"Invalid timezone: {value}")


# ---------------------------------------------------------------------------
# 顶层 AppConfig
# ---------------------------------------------------------------------------

T = TypeVar("T", bound=DataSourceBase)
NotifyTrigger = Literal["scheduled", "manual", "startup"]


def _default_notify_triggers() -> list[NotifyTrigger]:
    """返回默认通知触发来源。"""
    return ["scheduled"]


class _FilteredEnvSettingsSource(PydanticBaseSettingsSource):
    """仅保留带前缀且对应已知配置段或其直接字段的环境变量名。"""

    def __init__(self, source: EnvSettingsSource) -> None:
        super().__init__(source.settings_cls)
        self.source = source

    def get_field_value(
        self, field: FieldInfo, field_name: str
    ) -> tuple[Any, str, bool]:
        return self.source.get_field_value(field, field_name)

    def __call__(self) -> dict[str, Any]:
        source = self.source
        prefix = source.env_prefix
        canonical_names: set[str] = set()
        for section, field in self.settings_cls.model_fields.items():
            canonical_names.add(f"{prefix}{section}")
            model = field.annotation
            if isinstance(model, type) and issubclass(model, BaseModel):
                for key in model.model_fields:
                    canonical_names.add(f"{prefix}{section}_{key}")

        if not source.case_sensitive:
            canonical_names = {name.lower() for name in canonical_names}

        filtered = {
            name: value
            for name, value in source.env_vars.items()
            if name in canonical_names
        }
        source.env_vars = filtered
        return source()


class MetricsConfig(BaseModel):
    """Prometheus 指标端点配置。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    auth_token: str = ""


class FeedConfig(BaseModel):
    """RSS 订阅源配置。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    max_items: int = Field(default=7, ge=1, le=60)


class WebhookConfig(BaseModel):
    """单个通知 Webhook 配置。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: str
    type: Literal["wecom", "feishu", "dingtalk", "telegram", "generic"]
    url: SecretStr | None = None
    url_env: str | None = None
    secret: SecretStr | None = None
    secret_env: str | None = None
    chat_id: str | None = None
    templates: list[str] | None = None

    @model_validator(mode="before")
    @classmethod
    def resolve_environment_values(cls, value: Any) -> Any:
        """校验直接值与环境变量名互斥，并解析环境变量。"""
        if not isinstance(value, dict):
            return value
        data = dict(value)
        url = data.get("url")
        url_env = data.get("url_env")
        if (url is None) == (url_env is None):
            raise ValueError("exactly one of url or url_env is required")
        secret = data.get("secret")
        secret_env = data.get("secret_env")
        if secret is not None and secret_env is not None:
            raise ValueError("secret and secret_env are mutually exclusive")
        if url_env is not None:
            resolved_url = os.getenv(str(url_env))
            if resolved_url is None:
                raise ValueError(f"environment variable {url_env} is not set")
            data["url"] = SecretStr(resolved_url)
        if secret_env is not None:
            resolved_secret = os.getenv(str(secret_env))
            if resolved_secret is None:
                raise ValueError(f"environment variable {secret_env} is not set")
            data["secret"] = SecretStr(resolved_secret)
        return data

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        """校验 Webhook 名称非空。"""
        name = value.strip()
        if not name:
            raise ValueError("name cannot be empty")
        return name

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: SecretStr | None) -> SecretStr | None:
        """只接受 HTTP(S) Webhook URL。"""
        if value is None:
            return value
        url = value.get_secret_value()
        try:
            parsed = urlsplit(url)
            hostname = parsed.hostname
            parsed.port
        except ValueError as err:
            raise ValueError("url must be a valid http(s) URL") from err
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or not hostname:
            raise ValueError("url must be a valid http(s) URL")
        return value

    @field_validator("chat_id")
    @classmethod
    def normalize_chat_id(cls, value: str | None) -> str | None:
        """去除 Telegram 会话 ID 首尾空白。"""
        if value is None:
            return value
        return value.strip() or None

    @model_validator(mode="after")
    def validate_provider_fields(self) -> "WebhookConfig":
        """校验提供商特有字段。"""
        if self.type == "telegram" and not self.chat_id:
            raise ValueError("chat_id is required for telegram webhooks")
        return self


class NotifyConfig(BaseModel):
    """图片生成成功后的 Webhook 通知配置。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    once_per_day: bool = True
    triggers: list[NotifyTrigger] = Field(default_factory=_default_notify_triggers)
    timeout_sec: float = Field(default=10.0, gt=0)
    webhooks: list[WebhookConfig] = Field(default_factory=list)

    @field_validator("webhooks")
    @classmethod
    def validate_unique_names(cls, value: list[WebhookConfig]) -> list[WebhookConfig]:
        """校验 Webhook 名称唯一。"""
        names = [webhook.name for webhook in value]
        if len(names) != len(set(names)):
            raise ValueError("webhook names must be unique")
        return value


class AppConfig(BaseSettings):
    """应用主配置。"""

    model_config = SettingsConfigDict(
        extra="forbid",
        hide_input_in_errors=True,
        env_prefix="MOYUREN_",
        env_nested_delimiter="_",
        env_nested_max_split=1,
        env_file=".env",
        env_file_encoding="utf-8",
    )

    server: ServerConfig
    paths: PathsConfig
    scheduler: SchedulerConfig
    cache: CacheConfig
    ops: OpsConfig = Field(default_factory=OpsConfig)
    metrics: MetricsConfig = Field(default_factory=MetricsConfig)
    feed: FeedConfig = Field(default_factory=FeedConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    templates: TemplatesConfig
    data_sources: list[DataSource]
    logging: LoggingConfig
    network: NetworkConfig = Field(default_factory=NetworkConfig)
    instances: InstancesConfig = Field(default_factory=InstancesConfig)
    timezone: TimezoneConfig = Field(default_factory=TimezoneConfig)

    _templates_fingerprint: tuple[tuple[str, int, int], ...] | None = PrivateAttr(
        default=None
    )
    _templates_last_check: float = PrivateAttr(default=float("-inf"))
    _templates_reload_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    @model_validator(mode="after")
    def validate_unique_source_types(self) -> "AppConfig":
        """校验数据源类型唯一.

        Returns:
            当前应用配置实例.

        Raises:
            ValueError: 存在重复的数据源类型时抛出.
        """
        source_types = [source.type for source in self.data_sources]
        if len(set(source_types)) != len(source_types):
            raise ValueError("data_sources types must be unique")
        # 节假日默认启用：未配置时补默认项，仅显式 enabled: false 才禁用
        if "holiday" not in source_types:
            self.data_sources.append(HolidaySource())
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """定义应用配置来源优先级.

        Args:
            settings_cls: Pydantic settings 类.
            init_settings: 初始化参数配置源.
            env_settings: 环境变量配置源.
            dotenv_settings: .env 文件配置源.
            file_secret_settings: 文件 secret 配置源.

        Returns:
            按优先级排列的配置源元组.
        """
        return (
            _FilteredEnvSettingsSource(cast(EnvSettingsSource, env_settings)),
            _FilteredEnvSettingsSource(cast(EnvSettingsSource, dotenv_settings)),
            init_settings,
            file_secret_settings,
        )

    def get_source(self, source_type: type[T]) -> T | None:
        """按配置类型获取已启用的数据源.

        Args:
            source_type: 目标数据源配置类.

        Returns:
            匹配且 enabled 为 True 的数据源配置, 否则返回 None.
        """
        for source in self.data_sources:
            if isinstance(source, source_type):
                return source if source.enabled else None
        return None

    def get_templates_config(self) -> TemplatesConfig:
        """获取模板配置并按需发现模板文件.

        Returns:
            已填充 items 且 default 合法的模板配置.

        Raises:
            ValueError: default 指向不存在的模板名称时抛出.

        Side Effects:
            当 templates.items 为空时执行模板发现并写回 self.templates.items.
        """
        from app.services.template_discovery import TemplateDiscovery

        discovery = TemplateDiscovery()
        with self._templates_reload_lock:
            if not self.templates.items:
                items = discovery.discover(self.templates.dir, self.templates.config)
                self.templates.items = items
                self._templates_fingerprint = discovery.fingerprint(self.templates.dir)
                self._templates_last_check = time.monotonic()
            elif self.templates.hot_reload:
                now = time.monotonic()
                if now - self._templates_last_check >= self.templates.hot_reload_interval_sec:
                    # 目录指纹只包含一次 glob/stat，并按配置节流，避免频繁扫描模板目录。
                    self._templates_last_check = now
                    try:
                        fingerprint = discovery.fingerprint(self.templates.dir)
                        if fingerprint != self._templates_fingerprint:
                            items = discovery.discover(
                                self.templates.dir,
                                self.templates.config,
                                strict=True,
                            )
                            if self.templates.default and not any(
                                item.name == self.templates.default for item in items
                            ):
                                logging.getLogger(__name__).warning(
                                    "Default template '%s' was removed; using '%s'",
                                    self.templates.default,
                                    items[0].name,
                                )
                                self.templates.default = items[0].name
                            self.templates.items = items
                            self._templates_fingerprint = fingerprint
                    except Exception as exc:
                        logging.getLogger(__name__).warning(
                            "Template hot reload failed; keeping previous templates: %s",
                            exc,
                        )
        # 验证 default（无条件执行）
        if self.templates.default:
            names = [item.name for item in self.templates.items]
            if self.templates.default not in names:
                raise ValueError(
                    f"default template '{self.templates.default}' not found: {names}"
                )
        return self.templates

    async def get_templates_config_async(self) -> TemplatesConfig:
        """在工作线程中安全执行带同步锁的模板发现与热重载检查。"""
        import asyncio

        return await asyncio.to_thread(self.get_templates_config)

    @classmethod
    def from_yaml(cls, path: str = "config.yaml") -> "AppConfig":
        """从 YAML 文件加载并校验应用配置.

        Args:
            path: 配置文件路径.

        Returns:
            应用配置实例.

        Raises:
            FileNotFoundError: 配置文件不存在时抛出.
            ValueError: YAML 格式非法, 内容为空或配置校验失败时抛出.
        """
        config_path = Path(path)
        if not config_path.exists():
            raise FileNotFoundError(f"Configuration file not found: {path}")

        try:
            data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        except yaml.YAMLError as err:
            raise ValueError(f"Invalid YAML format: {err}") from err

        if not isinstance(data, dict) or not data:
            raise ValueError("Configuration file is empty")

        try:
            return cls(**data)
        except ValidationError as err:
            raise ValueError(f"Configuration validation failed: {err}") from err


def load_config(path: str = "config.yaml") -> AppConfig:
    """加载并校验应用配置。"""
    return AppConfig.from_yaml(path)
