"""应用主配置管理与子模块统一导出入口。"""

import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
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

from app.core.config_notify import (
    FeedConfig,
    MetricsConfig,
    NotifyConfig,
    NotifyTrigger,
    WebhookConfig,
    _default_notify_triggers,
)
from app.core.config_sources import (
    CrazyThursdaySource,
    DailyEnglishSource,
    DataSource,
    DataSourceBase,
    FunContentEndpoint,
    FunContentSource,
    GoldPriceSource,
    HolidaySource,
    InstancesConfig,
    NetworkConfig,
    NewsSource,
    SQLiteBackendConfig,
    StockIndexItem,
    StockIndexSource,
    _normalize_hostname,
)
from app.core.config_templates import (
    SOLAR_TERM_SEASONS,
    PaydayConfig,
    TemplateItemConfig,
    TemplateRenderConfig,
    TemplatesConfig,
    TextLimitsConfig,
    ThemesConfig,
    ViewportConfig,
)

_DAILY_TIME_PATTERN = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_UTC_OFFSET_PATTERN = re.compile(r"^UTC([+-])(\d{1,2})(?::(\d{2}))?$", re.IGNORECASE)

T = TypeVar("T", bound=DataSourceBase)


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
        """去除首尾空白并校验每项均为 24 小时制 HH:MM 格式。"""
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
        """要求每小时触发分钟数在 0–59 之间。"""
        if value < 0 or value > 59:
            raise ValueError("minute_of_hour must be between 0 and 59")
        return value

    @model_validator(mode="after")
    def validate_mode_specific(self) -> "SchedulerConfig":
        """daily 模式下要求 daily_times 非空。"""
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
        """要求缓存保留天数为正整数。"""
        if value <= 0:
            raise ValueError("retain_days must be positive")
        return value

    @field_validator("max_images_per_template_per_day")
    @classmethod
    def validate_max_images_per_template_per_day(cls, value: int) -> int:
        """要求单模板每日最多保留图片数不少于 1。"""
        if value < 1:
            raise ValueError("max_images_per_template_per_day must be at least 1")
        return value


class OpsConfig(BaseModel):
    """运维配置。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    api_key: str = ""
    preview_wait_timeout_sec: float = Field(default=2.0, gt=0, allow_inf_nan=False)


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
        """校验日志级别并统一转为大写。"""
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
        """校验时区：支持 IANA 时区名、UTC±HH[:MM]（0–14 小时），display 额外支持 local。"""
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


class _FilteredEnvSettingsSource(PydanticBaseSettingsSource):
    """过滤环境变量，仅放行匹配 MOYUREN_<段名> 或 MOYUREN_<段名>_<字段名> 的已知配置项。

    AppConfig 启用了 extra="forbid"，而 Webhook 等模块常使用 MOYUREN_WECOM_WEBHOOK_URL
    等同前缀自定义变量；此处白名单过滤可防止自定义变量被误判为未知顶层配置段。
    """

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
        """校验数据源类型不重复，并在未显式配置 holiday 时自动补入默认节假日源。

        Raises:
            ValueError: 存在重复的数据源类型。

        Side Effects:
            data_sources 未包含 holiday 时追加默认 HolidaySource()。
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
        """定义配置覆盖优先级：进程环境变量 > .env > YAML 初始化参数 > 文件 secret。"""
        # from_yaml 通过 cls(**data) 走 init_settings 传入，置于 env/.env 之后实现环境变量覆盖 YAML
        return (
            _FilteredEnvSettingsSource(cast(EnvSettingsSource, env_settings)),
            _FilteredEnvSettingsSource(cast(EnvSettingsSource, dotenv_settings)),
            init_settings,
            file_secret_settings,
        )

    def get_source(self, source_type: type[T]) -> T | None:
        """返回指定类型且已启用的数据源配置；未配置或已禁用时返回 None。"""
        for source in self.data_sources:
            if isinstance(source, source_type):
                return source if source.enabled else None
        return None

    def get_templates_config(self) -> TemplatesConfig:
        """获取模板配置，按需执行首次扫描或节流热重载。

        Returns:
            已填充 items 且 default 合法的模板配置。

        Raises:
            ValueError: 模板目录不存在、无有效模板，或 default 指向不存在的模板。

        Side Effects:
            首次调用填充 self.templates.items；开启 hot_reload 且到达检查间隔时，
            若目录指纹变化则以严格模式重扫（任一模板出错保留旧列表），原 default 被删时自动回退至首个模板。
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
        """从 YAML 加载主配置，并按优先级合并进程环境变量与 .env 覆盖项。

        Args:
            path: 配置文件路径。

        Returns:
            校验通过的应用配置实例。

        Raises:
            FileNotFoundError: 配置文件不存在。
            ValueError: YAML 语法错误、内容为空或字段校验失败。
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


__all__ = [
    "AppConfig",
    "CacheConfig",
    "CrazyThursdaySource",
    "DailyEnglishSource",
    "DataSource",
    "DataSourceBase",
    "FeedConfig",
    "FunContentEndpoint",
    "FunContentSource",
    "GoldPriceSource",
    "HolidaySource",
    "InstancesConfig",
    "LoggingConfig",
    "MetricsConfig",
    "NetworkConfig",
    "NewsSource",
    "NotifyConfig",
    "NotifyTrigger",
    "OpsConfig",
    "PathsConfig",
    "PaydayConfig",
    "SOLAR_TERM_SEASONS",
    "SQLiteBackendConfig",
    "SchedulerConfig",
    "ServerConfig",
    "StockIndexItem",
    "StockIndexSource",
    "TemplateItemConfig",
    "TemplateRenderConfig",
    "TemplatesConfig",
    "TextLimitsConfig",
    "ThemesConfig",
    "TimezoneConfig",
    "ViewportConfig",
    "WebhookConfig",
    "_default_notify_triggers",
    "_normalize_hostname",
    "load_config",
]
