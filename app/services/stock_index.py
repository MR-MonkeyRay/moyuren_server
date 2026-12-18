"""大盘指数行情获取（主备双源）、短 TTL 内存缓存、落盘快照降级与各市场交易日判定服务。"""

import asyncio
import json
import logging
import re
from datetime import datetime
from json import JSONDecodeError
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import httpx
from exchange_calendars.errors import DateOutOfBounds

from app.core.config import StockIndexItem, StockIndexSource
from app.core.fileutil import write_atomic
from app.core.metrics import FetchOutcome, record_source_fetch
from app.core.network import create_async_client, safe_exception_for_log
from app.services.gold_price import (
    parse_optional_finite_float,
    parse_positive_finite_price,
)

logger = logging.getLogger(__name__)

# 市场与交易所日历的映射
MARKET_CALENDAR_MAP = {
    "A": "XSHG",  # 上海证券交易所
    "HK": "XHKG",  # 香港交易所
    "US": "XNYS",  # 纽约证券交易所
}

# 回退使用的默认时区
DEFAULT_TIMEZONE = "Asia/Shanghai"

# 备用源（腾讯行情）代码：沪深指数按 secid 市场前缀推导，境外指数仅内置已与主源核对过点位的条目
_A_SHARE_SYMBOL_PREFIXES = {"1": "sh", "0": "sz"}
_FALLBACK_SYMBOLS = {"100.HSI": "hkHSI", "100.DJIA": "usDJI"}
# 备用源简版行情格式：v_s_sh000001="1~名称~代码~点位~涨跌额~涨跌幅~…";
_FALLBACK_QUOTE_RE = re.compile(r'v_s_([^=\s]+)="([^"]*)"')


def _resolve_fallback_symbol(item: StockIndexItem) -> str | None:
    """返回指数在备用行情源中的代码；无法确定对应关系时返回 None，避免错配指数。"""
    if item.fallback_symbol:
        return item.fallback_symbol
    if item.secid in _FALLBACK_SYMBOLS:
        return _FALLBACK_SYMBOLS[item.secid]
    prefix = _A_SHARE_SYMBOL_PREFIXES.get(item.secid.split(".", 1)[0])
    return f"{prefix}{item.code}" if item.market == "A" and prefix else None


class StockIndexService:
    """获取股票市场指数数据的服务。"""

    def __init__(
        self,
        config: StockIndexSource,
        proxy_url: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        cache_dir: Path | None = None,
    ) -> None:
        """根据配置初始化服务。

        Args:
            config: 股票指数配置。
            proxy_url: 可选的出站代理 URL。
            http_client: 可选的外部 HTTP 客户端，由调用方管理生命周期。
            cache_dir: 可选的快照目录；提供时将最近一次成功行情写入 stock_index.json，供重启后降级使用。
                快照写入依赖调用方持有的跨进程生成锁串行化。
        """
        self.config = config
        self._cache_file = cache_dir / "stock_index.json" if cache_dir is not None else None
        self._uncovered_markets: set[str] = set()
        self._cache: dict[str, Any] = {"data": None, "fetched_at": 0}
        self._calendars: dict[str, Any] = {}
        self._lock = asyncio.Lock()
        self._http_client: httpx.AsyncClient | None = http_client
        self._owns_http_client = False
        self._proxy_url = proxy_url
        self.namespace = "stock_index"
        self.last_outcome: FetchOutcome | None = None
        self._init_calendars()

    def _record_outcome(self, outcome: FetchOutcome) -> None:
        """记录本次获取结果并更新指标。"""
        self.last_outcome = outcome
        record_source_fetch(self.namespace, outcome)

    def _init_calendars(self) -> None:
        """为配置的市场初始化交易所日历。"""
        for market in dict.fromkeys(item.market for item in self.config.secids):
            calendar_code = MARKET_CALENDAR_MAP.get(market)
            if calendar_code is None:
                continue
            try:
                self._calendars[market] = xcals.get_calendar(calendar_code)
                logger.debug("Initialized calendar for %s: %s", market, calendar_code)
            except Exception as e:
                logger.warning("Failed to initialize calendar for %s: %s", market, e)
                self._calendars[market] = None

    async def _get_http_client(self) -> httpx.AsyncClient:
        """获取或创建 HTTP 客户端以复用连接。"""
        if self._http_client is None or (
            self._owns_http_client and self._http_client.is_closed
        ):
            self._http_client = create_async_client(
                timeout=self.config.timeout_sec, proxy_url=self._proxy_url
            )
            self._owns_http_client = True
        return self._http_client

    async def close(self) -> None:
        """关闭由服务自身管理的 HTTP 客户端。"""
        if (
            self._owns_http_client
            and self._http_client
            and not self._http_client.is_closed
        ):
            await self._http_client.aclose()
            self._http_client = None
            self._owns_http_client = False

    def _get_timezone(self, market: str) -> ZoneInfo:
        """获取市场时区，无效时回退到默认时区。"""
        tz_name = self.config.market_timezones.get(market, DEFAULT_TIMEZONE)
        try:
            return ZoneInfo(tz_name)
        except Exception:
            logger.warning(
                "Invalid timezone '%s' for market %s, using %s", tz_name, market, DEFAULT_TIMEZONE
            )
            return ZoneInfo(DEFAULT_TIMEZONE)

    async def fetch_indices(self, now: datetime | None = None) -> dict[str, Any]:
        """拉取大盘指数行情并计算各市场交易日状态；命中内存 TTL 直接返回，失败优先回退旧行情。

        缓存与旧行情的点位保持原样，交易日状态始终按 ``now`` 重算，避免跨日后沿用旧的开休市标记。

        Args:
            now: 当前参考时间；未传或无时区信息时默认对齐 A 股市场时区。

        Returns:
            包含 items、markets、is_trading_day、is_stale 与 is_data_missing 的行情字典。
        """
        if now is None:
            tz = self._get_timezone("A")
            now = datetime.now(tz)
        elif now.tzinfo is None:
            # 未携带时区的时间按默认时区处理
            tz = self._get_timezone("A")
            now = now.replace(tzinfo=tz)

        # 检查缓存
        cache_age = now.timestamp() - self._cache.get("fetched_at", 0)
        if cache_age < self.config.cache_ttl_sec and self._cache.get("data"):
            logger.debug("Returning cached stock index data")
            self._record_outcome("cache")
            return self._align_trading_days(self._cache["data"], now)

        async with self._lock:
            # 获取锁后再次检查缓存
            cache_age = now.timestamp() - self._cache.get("fetched_at", 0)
            if cache_age < self.config.cache_ttl_sec and self._cache.get("data"):
                self._record_outcome("cache")
                return self._align_trading_days(self._cache["data"], now)

            # 获取数据
            try:
                quotes = await self._fetch_quotes()
                trading_days = self._get_trading_days(now)

                items = self._process_quotes(quotes, trading_days, now)

                result = {
                    "items": items,
                    "updated": now.strftime("%Y/%m/%d %H:%M:%S"),
                    "updated_at": int(now.timestamp() * 1000),
                    "trading_day": trading_days,
                    "is_stale": False,
                }

                self._cache = {"data": result, "fetched_at": now.timestamp()}
                await asyncio.to_thread(self._save_snapshot, result)
                logger.info("Fetched %s stock indices", len(items))
                self._record_outcome("fresh")
                return result

            except Exception as e:
                logger.warning(
                    "Failed to fetch stock indices: %s",
                    safe_exception_for_log(
                        e,
                        self.config.quote_url,
                        self.config.fallback_quote_url,
                        self._proxy_url,
                    ),
                )
                # 进程重启后内存为空时，从落盘快照恢复最近一次成功行情
                if not self._cache.get("data"):
                    snapshot = await asyncio.to_thread(self._load_snapshot)
                    if snapshot is not None:
                        self._cache = {"data": snapshot, "fetched_at": 0}
                if self._cache.get("data"):
                    stale_data = self._align_trading_days(self._cache["data"], now)
                    stale_data["is_stale"] = True
                    self._record_outcome("stale")
                    return stale_data
                # 无可用历史行情时返回带 is_data_missing=True 的占位结构，模板据此提示“行情更新失败”而不计入旧缓存降级
                self._record_outcome("failed")
                return self._get_placeholder_data(now)

    def _align_trading_days(self, data: dict[str, Any], now: datetime) -> dict[str, Any]:
        """返回按 now 重算各市场交易日状态的行情副本，不修改缓存原件。"""
        trading_days = self._get_trading_days(now)
        return {
            **data,
            "trading_day": trading_days,
            "items": [
                {**item, "is_trading_day": trading_days.get(item.get("market"), True)}
                for item in data.get("items", [])
            ],
        }

    def _save_snapshot(self, data: dict[str, Any]) -> None:
        """原子写入最近一次成功行情；写入失败仅告警，不影响本次结果。"""
        if self._cache_file is None:
            return
        try:
            self._cache_file.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(
                self._cache_file,
                json.dumps({"data": data}, ensure_ascii=False, indent=2),
                fsync=True,
            )
        except (OSError, TypeError, ValueError) as e:
            logger.warning("Failed to save stock index snapshot: %s", e)

    def _load_snapshot(self) -> dict[str, Any] | None:
        """读取落盘行情快照；文件损坏、无有效点位或指数配置已变更时返回 None。"""
        if self._cache_file is None or not self._cache_file.exists():
            return None
        try:
            payload = json.loads(self._cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            logger.warning("Failed to load stock index snapshot: %s", e)
            return None

        data = payload.get("data") if isinstance(payload, dict) else None
        items = data.get("items") if isinstance(data, dict) else None
        if (
            not isinstance(data, dict)
            or not isinstance(items, list)
            or not all(isinstance(item, dict) for item in items)
            or not isinstance(data.get("updated"), str)
            or not isinstance(data.get("updated_at"), int)
            or [item.get("code") for item in items]
            != [item.code for item in self.config.secids]
            or not any(parse_positive_finite_price(item.get("price")) for item in items)
        ):
            logger.warning("Ignoring invalid or outdated stock index snapshot")
            return None
        return {
            **data,
            "items": [
                {**item, "name": configured.name, "market": configured.market}
                for item, configured in zip(items, self.config.secids, strict=True)
            ],
        }

    async def _fetch_quotes(self) -> list[dict[str, Any]]:
        """依次从主源与备用源获取行情，返回以东方财富字段名（f2/f3/f4/f12）表示的列表。"""
        try:
            return await self._fetch_primary_quotes()
        except Exception as e:
            if self.config.fallback_quote_url is None:
                raise
            logger.warning(
                "Primary stock quote source failed, trying fallback: %s",
                safe_exception_for_log(e, self.config.quote_url, self._proxy_url),
            )
        return await self._fetch_fallback_quotes(self.config.fallback_quote_url)

    def _require_usable_quotes(self, quotes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """要求至少一个已配置指数具备有效点位，否则视为获取失败，防止空行情覆盖有效缓存。"""
        codes = {item.code for item in self.config.secids}
        if not any(
            quote.get("f12") in codes
            and parse_positive_finite_price(quote.get("f2")) is not None
            for quote in quotes
        ):
            raise ValueError("Stock API returned no usable quotes")
        return quotes

    async def _fetch_fallback_quotes(self, base_url: str) -> list[dict[str, Any]]:
        """从腾讯行情接口获取简版行情，并转换为主源字段名。"""
        codes_by_symbol = {
            symbol: item.code
            for item in self.config.secids
            if (symbol := _resolve_fallback_symbol(item)) is not None
        }
        if not codes_by_symbol:
            raise ValueError("No stock index is mapped to the fallback source")

        client = await self._get_http_client()
        resp = await client.get(
            f"{base_url}{','.join(f's_{symbol}' for symbol in codes_by_symbol)}",
            timeout=httpx.Timeout(self.config.timeout_sec),
        )
        resp.raise_for_status()

        quotes: list[dict[str, Any]] = []
        for symbol, payload in _FALLBACK_QUOTE_RE.findall(
            resp.content.decode("gb18030", errors="replace")
        ):
            fields = payload.split("~")
            if symbol not in codes_by_symbol or len(fields) < 6:
                continue
            quotes.append(
                {
                    "f12": codes_by_symbol[symbol],
                    "f2": fields[3],
                    "f4": fields[4],
                    "f3": fields[5],
                }
            )
        usable = self._require_usable_quotes(quotes)
        logger.info("Fetched stock quotes from fallback source")
        return usable

    async def _fetch_primary_quotes(self) -> list[dict[str, Any]]:
        """从东方财富 API 获取行情。"""
        secids = ",".join(item.secid for item in self.config.secids)
        url = f"{self.config.quote_url}?fltt=2&fields=f2,f3,f4,f12,f14&secids={secids}"

        client = await self._get_http_client()
        resp = await client.get(url, timeout=httpx.Timeout(self.config.timeout_sec))
        resp.raise_for_status()

        try:
            data = resp.json()
        except JSONDecodeError as e:
            logger.error("Failed to parse API response as JSON: %s", e)
            raise ValueError("Invalid JSON response from stock API") from e

        if not isinstance(data, dict):
            raise ValueError("Unexpected stock API response structure")
        if data.get("rc") != 0:
            raise ValueError(f"API returned error: {data.get('msg', 'unknown')}")

        body = data.get("data")
        diff = body.get("diff") if isinstance(body, dict) else None
        return self._require_usable_quotes(
            [quote for quote in diff if isinstance(quote, dict)]
            if isinstance(diff, list)
            else []
        )

    def _get_trading_days(self, now: datetime) -> dict[str, bool]:
        """使用 exchange_calendars 获取各市场的交易日状态。

        上交所日历仅覆盖至已公布休市安排的年份，越界时按工作日判断；
        A 股法定休假日由 ``close_a_shares_on_holidays`` 结合节假日数据统一修正。

        Args:
            now: 当前时间。

        Returns:
            市场代码到交易日状态的映射字典。
        """
        trading_days: dict[str, bool] = {}

        for market in dict.fromkeys(item.market for item in self.config.secids):
            # 按各市场时区获取当地日期
            tz = self._get_timezone(market)
            local_now = now.astimezone(tz)
            local_date = local_now.date()

            calendar = self._calendars.get(market)
            if calendar is not None:
                try:
                    trading_days[market] = calendar.is_session(local_date)
                    continue
                except DateOutOfBounds:
                    # 越界会持续整年，每个市场仅提示一次，避免每轮生成重复告警
                    if market not in self._uncovered_markets:
                        self._uncovered_markets.add(market)
                        logger.warning(
                            "Trading calendar for %s does not cover %s, using weekday check",
                            market,
                            local_date,
                        )
                except Exception as e:
                    logger.warning("Failed to check trading day for %s: %s", market, e)
            trading_days[market] = local_now.weekday() < 5

        return trading_days

    def _process_quotes(
        self,
        quotes: list[dict[str, Any]],
        trading_days: dict[str, bool],
        now: datetime,
    ) -> list[dict[str, Any]]:
        """按配置顺序处理行情，始终使用配置的名称。"""
        # 建立按代码查询的映射
        quote_map = {q.get("f12"): q for q in quotes}

        items: list[dict[str, Any]] = []
        for item in self.config.secids:
            code = item.code
            quote = quote_map.get(code)
            market = item.market
            is_trading_day = trading_days.get(market, True)

            if not quote:
                # 为缺失的指数添加占位数据
                items.append(
                    {
                        "code": code,
                        "name": item.name,
                        "price": None,
                        "change": None,
                        "change_pct": None,
                        "trend": "flat",
                        "market": market,
                        "is_trading_day": is_trading_day,
                    }
                )
                continue

            # 上游以 "-" 表示暂无数据，统一转为 None 以符合响应模型的数值类型
            price = parse_positive_finite_price(quote.get("f2"))
            change = parse_optional_finite_float(quote.get("f4"))
            change_pct = parse_optional_finite_float(quote.get("f3"))

            trend = "flat"
            if change_pct is not None and change_pct != 0:
                trend = "up" if change_pct > 0 else "down"

            items.append(
                {
                    "code": code,
                    "name": item.name,
                    "price": price,
                    "change": change,
                    "change_pct": change_pct,
                    "trend": trend,
                    "market": market,
                    "is_trading_day": is_trading_day,
                }
            )

        return items

    def _get_placeholder_data(self, now: datetime) -> dict[str, Any]:
        """API 失败时获取占位数据。"""
        return {
            "items": [],
            "updated": now.strftime("%Y/%m/%d %H:%M:%S"),
            "updated_at": int(now.timestamp() * 1000),
            "trading_day": self._get_trading_days(now),
            "is_stale": True,
            "is_data_missing": True,
        }
