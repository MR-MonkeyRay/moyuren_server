"""金价服务模块。"""

import logging
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx

from app.core.config import GoldPriceSource, InstancesConfig
from app.core.network import create_async_client, safe_exception_for_log
from app.services.daily_cache import DailyCache
from app.services.instances import InstanceRouter

# 今日价与回收价的最大相对偏差；真实行情通常在 1% 以内，远超该值说明上游数据错乱
_MAX_PRICE_GAP_RATIO = 0.15
# 今日价允许越出当日高低价区间的相对误差，容忍上游字段刷新不同步
_DAY_RANGE_TOLERANCE = 0.02


def parse_positive_finite_price(value: Any) -> float | None:
    """解析并校验正有限浮点数价格，拒绝布尔值、空串、NaN/Inf 及非正数。

    Args:
        value: 待校验的原始价格字段。

    Returns:
        合法正有限浮点数；校验失败返回 ``None``。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        if not cleaned:
            return None
        raw: str | int | float = cleaned
    elif isinstance(value, (int, float)):
        raw = value
    else:
        return None

    try:
        num = float(raw)
    except (ValueError, TypeError):
        return None

    if not math.isfinite(num) or num <= 0:
        return None
    return num


def parse_optional_finite_float(value: Any) -> float | None:
    """解析可选的有限浮点数（如涨跌幅百分比），支持尾随百分号。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        cleaned = value.strip().rstrip("%").strip().replace(",", "")
        if not cleaned:
            return None
        raw: str | int | float = cleaned
    elif isinstance(value, (int, float)):
        raw = value
    else:
        return None

    try:
        num = float(raw)
    except (ValueError, TypeError):
        return None
    return num if math.isfinite(num) else None


def is_plausible_gold_quote(
    today_price: float,
    sell_price: float,
    high_price: float | None = None,
    low_price: float | None = None,
) -> bool:
    """校验金价各字段是否自洽，用于剔除返回错乱数据的公共实例。

    Args:
        today_price: 今日金价。
        sell_price: 回收价。
        high_price: 可选当日最高价。
        low_price: 可选当日最低价。

    Returns:
        买卖价偏差合理，且高低价（如提供）不倒挂并能覆盖今日价时返回 True。
    """
    if abs(today_price - sell_price) > today_price * _MAX_PRICE_GAP_RATIO:
        return False
    if high_price is not None and low_price is not None and low_price > high_price:
        return False
    if high_price is not None and today_price > high_price * (1 + _DAY_RANGE_TOLERANCE):
        return False
    return low_price is None or today_price >= low_price * (1 - _DAY_RANGE_TOLERANCE)


class GoldPriceService:
    """获取金价数据的服务。"""

    def __init__(
        self,
        config: GoldPriceSource,
        http_client: httpx.AsyncClient | None = None,
        logger: logging.Logger | None = None,
        proxy_url: str | None = None,
        instances: InstancesConfig | None = None,
    ) -> None:
        """初始化金价服务。

        Args:
            config: 金价接口配置，包含 URL 和超时时间。
            http_client: 可选外部 HTTP 客户端；提供时由调用方负责生命周期。
            logger: 可选日志记录器；未提供时使用当前模块 logger。
            proxy_url: 可选全局代理 URL；仅在未注入 HTTP 客户端时生效。
            instances: 全局 60s 公共实例配置；主源不可用时按健康度切换。
        """
        self.config = config
        self._http_client = http_client
        self._logger = logger if logger else logging.getLogger(__name__)
        self._proxy_url = proxy_url
        self._router = InstanceRouter.from_config(
            instances,
            self._logger,
            proxy_url=proxy_url,
            timeout_sec=float(config.timeout_sec),
            http_client=http_client,
        )

    @asynccontextmanager
    async def _get_client(self) -> AsyncIterator[httpx.AsyncClient]:
        """优先复用注入的 HTTP 客户端，否则临时创建。"""
        if self._http_client is not None:
            yield self._http_client
        else:
            async with create_async_client(
                timeout=self.config.timeout_sec, proxy_url=self._proxy_url
            ) as client:
                yield client

    def _parse_response(self, data: Any) -> dict[str, Any] | None:
        """解析金价 API 响应并严格校验数值有限性、正值约束与各价格字段的自洽性。

        Returns:
            解析成功返回含 today_price、sell_price、unit（及可选真实涨跌字段）的字典，否则 None。
        """
        if not isinstance(data, dict):
            self._logger.warning(
                "Gold price API returned non-dict response: %s", type(data).__name__
            )
            return None
        data_field = data.get("data")
        if not isinstance(data_field, dict):
            self._logger.warning("Unexpected gold price API response structure")
            return None

        metals = data_field.get("metals")
        if not isinstance(metals, list):
            self._logger.warning("Unexpected gold price API response structure")
            return None

        for metal in metals:
            if isinstance(metal, dict) and metal.get("name") == "今日金价":
                today_raw = metal.get("today_price")
                sell_raw = metal.get("sell_price")
                today_price = parse_positive_finite_price(today_raw)
                sell_price = parse_positive_finite_price(sell_raw)
                if today_price is None or sell_price is None:
                    self._logger.warning(
                        "Invalid gold price numeric fields in API response"
                    )
                    return None
                if not is_plausible_gold_quote(
                    today_price,
                    sell_price,
                    parse_positive_finite_price(metal.get("high_price")),
                    parse_positive_finite_price(metal.get("low_price")),
                ):
                    self._logger.warning(
                        "Implausible gold price in API response: today=%s, sell=%s",
                        today_price,
                        sell_price,
                    )
                    return None

                raw_unit = metal.get("unit")
                unit = (
                    raw_unit.strip()
                    if isinstance(raw_unit, str) and raw_unit.strip()
                    else "元/克"
                )
                parsed: dict[str, Any] = {
                    "today_price": today_raw,
                    "sell_price": sell_raw,
                    "unit": unit,
                }
                for change_key in ("change_pct", "change_percent", "change_rate"):
                    change_val = parse_optional_finite_float(metal.get(change_key))
                    if change_val is not None:
                        parsed["change_pct"] = change_val
                        break
                for prev_key in ("yesterday_price", "pre_price", "prev_close"):
                    prev_val = parse_positive_finite_price(metal.get(prev_key))
                    if prev_val is not None:
                        parsed["yesterday_price"] = prev_val
                        break
                return parsed

        self._logger.warning("No '今日金价' found in gold price API response")
        return None

    async def fetch_gold_price(self) -> dict[str, Any] | None:
        """从 API 获取今日金价。

        主源不可用时按健康度切换到 60s 公共实例。

        Returns:
            成功返回含 today_price、sell_price、unit（及可选 change_pct、yesterday_price）的字典，否则返回 None。
        """
        try:
            async with self._get_client() as client:
                result = await self._router.fetch_json(
                    client,
                    self.config.url,
                    parse=self._parse_response,
                    timeout=httpx.Timeout(self.config.timeout_sec),
                )
                return result[1] if result is not None else None
        except Exception as e:
            self._logger.warning(
                "Failed to fetch gold price: %s",
                safe_exception_for_log(e, self.config.url, self._proxy_url),
            )
        return None


class CachedGoldPriceService(DailyCache[dict[str, Any]]):
    """带日级缓存的金价服务。"""

    def __init__(
        self,
        config: GoldPriceSource,
        logger: logging.Logger,
        cache_dir: Path,
        http_client: httpx.AsyncClient | None = None,
        proxy_url: str | None = None,
        instances: InstancesConfig | None = None,
    ) -> None:
        """初始化带日级缓存的金价服务。

        Args:
            config: 金价接口配置。
            logger: 日志记录器。
            cache_dir: 日级缓存目录。
            http_client: 可选外部 HTTP 客户端。
            proxy_url: 可选全局代理 URL；仅在未注入 HTTP 客户端时生效。
            instances: 全局 60s 公共实例配置；主源不可用时按健康度切换。

        Side Effects:
            初始化 gold_price 缓存命名空间并创建内部 GoldPriceService。
        """
        super().__init__("gold_price", cache_dir, logger)
        self._service = GoldPriceService(
            config, http_client, logger, proxy_url=proxy_url, instances=instances
        )

    def is_cache_valid(self) -> bool:
        """检查缓存是否未过期且包含合法、自洽的价格。"""
        if not super().is_cache_valid():
            return False
        return self.load_cache() is not None

    def load_cache(self) -> dict[str, Any] | None:
        """加载金价缓存并拦截历史脏缓存条目。"""
        data = super().load_cache()
        if not isinstance(data, dict):
            return None
        today_price = parse_positive_finite_price(data.get("today_price"))
        sell_price = parse_positive_finite_price(data.get("sell_price"))
        if today_price is None or sell_price is None:
            self.logger.warning(
                "Ignoring invalid cached gold_price entry with non-positive/non-finite price"
            )
            return None
        if not is_plausible_gold_quote(today_price, sell_price):
            self.logger.warning(
                "Ignoring implausible cached gold_price entry: today=%s, sell=%s",
                today_price,
                sell_price,
            )
            return None
        return data

    async def fetch_fresh(self) -> dict[str, Any] | None:
        """从金价接口获取新鲜数据。

        Returns:
            解析后的金价字典；接口失败、响应结构异常或解析失败时返回 None。
        """
        return await self._service.fetch_gold_price()
