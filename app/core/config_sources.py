"""数据源、公共实例与全局网络配置子模块。"""

import logging
import re
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_FUN_CONTENT_ENDPOINT_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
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
