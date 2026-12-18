"""全局网络代理、60s 公共实例与各数据源配置模型。"""

import logging
import re
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_FUN_CONTENT_ENDPOINT_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
_STOCK_INDEX_SECID_PATTERN = re.compile(r"^\d+\.[A-Za-z0-9]+$")
_STOCK_FALLBACK_SYMBOL_PATTERN = re.compile(r"^[a-z]{2}[A-Za-z0-9.]+$")
_HOST_LABEL_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

def _normalize_hostname(value: str) -> str:
    """转小写并校验裸域名（不含协议、端口、路径或通配符）。"""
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
        """过滤非法 GitHub 代理前缀，仅保留无 query/fragment 的 HTTP(S) URL。

        Side Effects:
            跳过非法地址时记录 warning 日志（单个失效镜像不阻断服务启动）。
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
        """校验可选的出站代理 URL，并提前拦截 Chromium 不支持的带认证 SOCKS5 代理。"""
        from app.core.network import normalize_proxy_url, playwright_proxy_config

        normalized_proxy_url = normalize_proxy_url(value)
        playwright_proxy_config(normalized_proxy_url)
        return normalized_proxy_url


class InstancesConfig(BaseModel):
    """60s 公共实例池配置。

    主域名（60s.viki.moe）对部分机房或海外出口 IP 会返回 Cloudflare 403；
    主源不可用时，新闻、趣味内容、疯狂星期四与金价共享此实例池按健康度切换。
    """

    model_config = ConfigDict(extra="forbid")

    list_url: str | None = None
    urls: list[str] | None = None
    allowlist: list[str] | None = None

    @field_validator("allowlist")
    @classmethod
    def validate_allowlist(cls, value: list[str] | None) -> list[str] | None:
        """校验自动发现实例白名单（仅作用于 list_url 发现结果，不影响手动 urls；*.suffix 仅匹配子域名）。"""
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
        """去除实例基地址首尾空白与末尾斜杠，全空时归一为 None。"""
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
        """要求请求超时秒数为正整数。"""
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
        """要求新闻源 URL 非空。"""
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
        """要求端点名为小写字母开头的字母、数字或下划线标识符。"""
        if not _FUN_CONTENT_ENDPOINT_NAME_PATTERN.match(value):
            raise ValueError("name must match pattern ^[a-z][a-z0-9_]*$")
        return value

    @field_validator("url", "data_path", "display_title")
    @classmethod
    def validate_non_empty(cls, value: str) -> str:
        """要求端点 URL、数据路径和展示标题均非空。"""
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
        """要求至少配置一个趣味内容端点。"""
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
        """要求疯狂星期四数据源 URL 非空。"""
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
        """解析词典数据库路径：db_path 为绝对路径时原样返回，否则拼接到 cache_dir 下。"""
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
        """要求难度范围为 [min, max] 二元列表，且满足 1 <= min <= max <= 5。"""
        if len(value) != 2:
            raise ValueError("difficulty_range must have exactly 2 elements")
        if not (1 <= value[0] <= value[1] <= 5):
            raise ValueError("difficulty_range must satisfy 1 <= min <= max <= 5")
        return value

    @field_validator("word_api_url")
    @classmethod
    def validate_word_api_url(cls, value: str) -> str:
        """要求随机单词 API 地址以 http:// 或 https:// 开头。"""
        if not value.startswith(("http://", "https://")):
            raise ValueError("word_api_url must start with http:// or https://")
        return value

    @field_validator("max_retries")
    @classmethod
    def validate_max_retries(cls, value: int) -> int:
        """要求选词最大尝试次数为正整数。"""
        if value <= 0:
            raise ValueError("max_retries must be positive")
        return value

    @field_validator("api_failure_threshold")
    @classmethod
    def validate_api_failure_threshold(cls, value: int) -> int:
        """要求连续失败熔断阈值不少于 1。"""
        if value < 1:
            raise ValueError("api_failure_threshold must be >= 1")
        return value


class StockIndexItem(BaseModel):
    """单个股票指数配置项（由 secid 自动提取指数代码 code）。

    Attributes:
        fallback_symbol: 备用行情源中的代码（如 ``hkHSI``）；未配置时沪深指数与内置境外指数自动推导。
    """

    model_config = ConfigDict(extra="forbid")

    secid: str
    code: str = ""
    name: str
    market: str
    fallback_symbol: str | None = None

    @field_validator("fallback_symbol")
    @classmethod
    def validate_fallback_symbol(cls, value: str | None) -> str | None:
        """要求备用行情代码为两位小写市场前缀加字母、数字或点号。"""
        if value is not None and not _STOCK_FALLBACK_SYMBOL_PATTERN.fullmatch(value):
            raise ValueError("fallback_symbol must look like 'sh000001' or 'hkHSI'")
        return value

    @model_validator(mode="before")
    @classmethod
    def derive_code(cls, data: Any) -> Any:
        """校验 <市场前缀>.<指数代码> 格式的 secid，并提取点号后的代码覆盖写入 code。"""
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
    fallback_quote_url: str | None = "https://qt.gtimg.cn/q="
    secids: list[StockIndexItem] = Field(min_length=1)
    market_timezones: dict[str, str]
    cache_ttl_sec: int = 60

    @field_validator("quote_url")
    @classmethod
    def validate_quote_url(cls, value: str) -> str:
        """要求行情接口 URL 非空。"""
        if not value:
            raise ValueError("quote_url cannot be empty")
        return value

    @field_validator("fallback_quote_url")
    @classmethod
    def validate_fallback_quote_url(cls, value: str | None) -> str | None:
        """将空白备用行情地址归一为 None（禁用），其余要求以 http:// 或 https:// 开头。"""
        if value is None or not value.strip():
            return None
        normalized = value.strip()
        if not normalized.startswith(("http://", "https://")):
            raise ValueError("fallback_quote_url must start with http:// or https://")
        return normalized

    @field_validator("market_timezones")
    @classmethod
    def validate_market_timezones(cls, value: dict[str, str]) -> dict[str, str]:
        """要求市场时区映射非空。"""
        if not value:
            raise ValueError("market_timezones cannot be empty")
        return value

    @model_validator(mode="after")
    def validate_stock_indices(self) -> "StockIndexSource":
        """要求指数代码不重复，且每个指数的 market 均已在 market_timezones 中配置时区。"""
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
        """要求行情内存缓存 TTL 秒数为正整数。"""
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
        """要求金价源 URL 非空且以 http:// 或 https:// 开头。"""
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
