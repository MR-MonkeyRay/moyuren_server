"""业务计算辅助模块：数据新鲜度、行情/金价规范化、发薪日推算与节日去重合并。"""

import calendar
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.core.config import PaydayConfig
from app.services.gold_price import (
    parse_optional_finite_float,
    parse_positive_finite_price,
)


_A_SHARE_TIMEZONE = ZoneInfo("Asia/Shanghai")


def _extract_news_date(raw_data: dict[str, Any]) -> date | None:
    """从原始新闻数据中提取日期并规范化。"""
    news = raw_data.get("news")
    if not isinstance(news, dict):
        return None
    data = news.get("data")
    if not isinstance(data, dict):
        return None
    value = data.get("date")
    if not isinstance(value, str):
        return None

    normalized = value.strip()
    for pattern in ("%Y-%m-%d", "%Y/%m/%d", "%Y年%m月%d日"):
        try:
            return datetime.strptime(normalized, pattern).date()
        except ValueError:
            continue
    return None


def _compute_data_freshness(
    raw_data: dict[str, Any], business_date: date
) -> dict[str, bool | str | None | list[str]]:
    """汇总数据新鲜度：任一数据源走旧缓存或新闻日期异于业务日均标为 is_stale；source_date 仅记录新闻源日期。"""
    news_date = _extract_news_date(raw_data)
    raw_stale_sources = raw_data.get("stale_sources")
    stale_sources = (
        list(dict.fromkeys(item for item in raw_stale_sources if isinstance(item, str)))
        if isinstance(raw_stale_sources, list)
        else []
    )
    news_is_stale = news_date is not None and news_date != business_date
    return {
        "is_stale": bool(stale_sources) or news_is_stale,
        "news_is_stale": news_is_stale,
        "source_date": news_date.isoformat() if news_date is not None else None,
        "stale_sources": stale_sources,
    }


def truncate_text(value: str, limit: int) -> str:
    """按最大字符数截断文本（要求 limit >= 1，省略号计入总长度）。"""
    if len(value) <= limit:
        return value
    if limit == 1:
        return "…"
    return f"{value[: limit - 1]}…"


def _is_statutory_day_off(holidays: Any, day: date) -> bool:
    """判断日期是否落在法定休假区间内（忽略补班条目与格式无效的条目）。"""
    if not isinstance(holidays, list):
        return False
    for item in holidays:
        if not isinstance(item, dict) or item.get("is_off_day", True) is False:
            continue
        start = item.get("start_date")
        end = item.get("end_date") or start
        if not isinstance(start, str) or not isinstance(end, str):
            continue
        try:
            if date.fromisoformat(start) <= day <= date.fromisoformat(end):
                return True
        except ValueError:
            continue
    return False


def close_a_shares_on_holidays(stock_indices: Any, holidays: Any, now: datetime) -> Any:
    """在法定休假日将 A 股标记为休市，补足上交所日历尚未覆盖的年份。

    A 股在法定休假日必然休市，因此该修正只会把“开市”改为“休市”，日历已覆盖时不改变结果。

    Args:
        stock_indices: 行情服务返回的原始字典；非字典时原样返回。
        holidays: 节假日服务返回的假期列表。
        now: 本次生成的时间快照，按上海时区换算 A 股当地日期。

    Returns:
        修正后的行情副本；无需修正时原样返回。
    """
    local_day = now.astimezone(_A_SHARE_TIMEZONE).date() if now.tzinfo else now.date()
    if not isinstance(stock_indices, dict) or not _is_statutory_day_off(holidays, local_day):
        return stock_indices

    adjusted = dict(stock_indices)
    trading_day = adjusted.get("trading_day")
    if isinstance(trading_day, dict) and "A" in trading_day:
        adjusted["trading_day"] = {**trading_day, "A": False}
    items = adjusted.get("items")
    if isinstance(items, list):
        adjusted["items"] = [
            {**item, "is_trading_day": False}
            if isinstance(item, dict) and item.get("market") == "A"
            else item
            for item in items
        ]
    return adjusted


def compute_stock_indices_payload(
    raw_data: dict[str, Any], now: datetime | None = None
) -> dict[str, Any]:
    """计算模板所需的股票指数数据字典；传入 now 时按法定假期修正 A 股休市状态。"""
    data = raw_data.get("stock_indices")
    if now is not None:
        data = close_a_shares_on_holidays(data, raw_data.get("holidays"), now)
    if not isinstance(data, dict):
        return {
            "indices": [],
            "updated": None,
            "is_stale": False,
            "is_data_missing": True,
        }

    items_raw = data.get("items")
    if not isinstance(items_raw, list):
        return {
            "indices": [],
            "updated": None,
            "is_stale": False,
            "is_data_missing": True,
        }

    items = []
    for item in items_raw:
        if not isinstance(item, dict):
            continue

        price = item.get("price")
        if price is not None:
            try:
                price_str = f"{float(price):,.2f}"
            except (TypeError, ValueError):
                price_str = "--"
        else:
            price_str = "--"

        change_pct = item.get("change_pct")
        if change_pct is not None:
            try:
                pct_value = float(change_pct)
                change_pct_str = f"{'+' if pct_value > 0 else ''}{pct_value:.2f}%"
            except (TypeError, ValueError):
                change_pct_str = "--"
        else:
            change_pct_str = "--"

        is_trading_day_raw = item.get("is_trading_day", True)
        if isinstance(is_trading_day_raw, str):
            is_trading_day = is_trading_day_raw.lower() not in ["false", "0", ""]
        else:
            is_trading_day = bool(is_trading_day_raw)

        items.append(
            {
                "name": item.get("name") or "",
                "price": price_str,
                "change_pct": change_pct_str,
                "trend": item.get("trend") or "flat",
                "market": item.get("market") or "",
                "is_trading_day": is_trading_day,
            }
        )

    return {
        "indices": items,
        "updated": data.get("updated"),
        "is_stale": data.get("is_stale", False),
        "is_data_missing": bool(data.get("is_data_missing")) or not items,
    }


def compute_gold_price_payload(
    raw_data: dict[str, Any], truncate_fn: Callable[[str, int], str]
) -> dict[str, Any] | None:
    """计算模板所需的金价数据（区分买卖折价与真实日涨跌）。"""
    data = raw_data.get("gold_price")
    if not isinstance(data, dict) or "sell_price" not in data:
        return None

    today_price = parse_positive_finite_price(data.get("today_price"))
    if today_price is None:
        return None

    raw_sell = data.get("sell_price")
    if raw_sell is None or isinstance(raw_sell, bool):
        return None
    sell_price = parse_optional_finite_float(raw_sell)
    if sell_price is None or sell_price < 0:
        return None

    # 允许 sell_price == 0 兼容无回收价场景（此时 recycle_price 为 None）；spread_pct 为买卖折溢价率，不混同于日涨跌幅 change_pct
    spread = today_price - sell_price
    spread_pct = (spread / sell_price) * 100 if sell_price > 0 else 0.0
    recycle_price = f"{sell_price:.2f}" if sell_price > 0 else None

    real_change_pct = parse_optional_finite_float(data.get("change_pct"))
    if real_change_pct is None:
        yesterday_price = parse_positive_finite_price(data.get("yesterday_price"))
        if yesterday_price is not None:
            real_change_pct = ((today_price - yesterday_price) / yesterday_price) * 100

    if real_change_pct is not None:
        trend = "up" if real_change_pct > 0 else ("down" if real_change_pct < 0 else "flat")
        change_pct_str: str | None = f"{real_change_pct:+.2f}%"
    else:
        trend = "flat"
        change_pct_str = None

    raw_unit = data.get("unit")
    unit = (
        truncate_fn(raw_unit.strip(), 16)
        if isinstance(raw_unit, str) and raw_unit.strip()
        else "元/克"
    )

    return {
        "name": "今日金价",
        "price": f"{today_price:.2f}",
        "recycle_price": recycle_price,
        "unit": unit,
        "spread_pct": f"{spread_pct:+.2f}%",
        "change_pct": change_pct_str,
        "trend": trend,
    }


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    """按月偏移年月并处理跨年进退位。"""
    month_index = (year * 12 + (month - 1)) + delta
    return month_index // 12, (month_index % 12) + 1


def resolve_payday_for_month(payday: PaydayConfig, year: int, month: int) -> date:
    """计算指定年月的实际发薪日（含短月钳位与周末提前/顺延规则）。"""
    last_day = calendar.monthrange(year, month)[1]
    clamped_day = min(payday.day_of_month, last_day)
    target = date(year, month, clamped_day)
    weekday = target.weekday()
    if payday.shift_weekend == "before":
        if weekday == 5:
            return target - timedelta(days=1)
        if weekday == 6:
            return target - timedelta(days=2)
    elif payday.shift_weekend == "after":
        if weekday == 5:
            return target + timedelta(days=2)
        if weekday == 6:
            return target + timedelta(days=1)
    return target


def compute_payday_payload(payday: PaydayConfig, today: date) -> dict[str, Any] | None:
    """计算下一个发薪日倒计时；未启用时返回 None。"""
    if not payday.enabled:
        return None
    # 枚举 (-1, 0, 1, 2) 四个月：纳入上月（-1）以覆盖“上月末发薪遇周末顺延跨入本月初”的边界
    candidates = [
        resolve_payday_for_month(payday, *_shift_month(today.year, today.month, offset))
        for offset in (-1, 0, 1, 2)
    ]
    target_date = next(
        (candidate for candidate in sorted(set(candidates)) if candidate >= today),
        candidates[-1],
    )
    days_left = (target_date - today).days
    return {
        "date": target_date.isoformat(),
        "days_left": days_left,
        "is_today": days_left == 0,
        "day_of_month": payday.day_of_month,
    }


def merge_upcoming_holidays(
    legal_holidays: Any,
    solar_festivals: list[Any],
    lunar_festivals: list[Any],
    holiday_name_limit: int,
) -> list[dict[str, Any]]:
    """整合法定节假日、农历节日与公历节日并按倒计时排序。"""
    name_map: dict[str, dict[str, Any]] = {}
    special_name_simplify = {
        "广西壮族自治区三月三": "三月三",
        "西藏百万农奴解放纪念日": "农奴解放日",
        "新疆肉孜节": "肉孜节",
        "新疆古尔邦节": "古尔邦节",
        "宁夏开斋节": "开斋节",
        "宁夏古尔邦节": "古尔邦节",
    }
    prefixes = (
        "广西壮族自治区",
        "新疆维吾尔自治区",
        "西藏自治区",
        "内蒙古自治区",
        "宁夏回族自治区",
        "新疆",
        "西藏",
        "内蒙古",
        "宁夏",
        "广西",
    )

    def simplify_holiday_name(name: str) -> str:
        if name in special_name_simplify:
            return special_name_simplify[name]
        for prefix in prefixes:
            if name.startswith(prefix):
                simplified = name[len(prefix) :]
                if simplified:
                    return simplified
        return name

    if legal_holidays and isinstance(legal_holidays, list):
        for h in legal_holidays:
            if not isinstance(h, dict):
                continue
            raw_name = h.get("name", "")
            start_date = h.get("start_date", "")
            if raw_name and start_date:
                name = simplify_holiday_name(raw_name)
                try:
                    duration = int(h.get("duration", 1))
                except (TypeError, ValueError):
                    duration = 1
                try:
                    days_left = int(h.get("days_left", 0))
                except (TypeError, ValueError):
                    days_left = 0

                is_off_day_raw = h.get("is_off_day", True)
                if isinstance(is_off_day_raw, str):
                    is_off_day = is_off_day_raw.lower() not in ["false", "0", ""]
                else:
                    is_off_day = bool(is_off_day_raw) if is_off_day_raw is not None else True

                candidate = {
                    "name": name,
                    "start_date": start_date,
                    "end_date": h.get("end_date") or start_date,
                    "duration": duration,
                    "days_left": days_left,
                    "is_legal_holiday": True,
                    "color": "#E67E22",
                    "is_off_day": is_off_day,
                }
                existing = name_map.get(name)
                if existing is None or days_left < existing["days_left"]:
                    name_map[name] = candidate

    preserved_names = {"春节", "元旦", "清明", "端午", "中秋", "国庆", "劳动"}

    def normalize_name(name: str) -> str:
        """剥离“节假期/假期/节日/节”后缀提取词干，用于跨源同义节日去重。"""
        if name in preserved_names:
            return name
        for suffix in ("节假期", "假期", "节日", "节"):
            if name.endswith(suffix) and len(name) > len(suffix):
                core = name[: -len(suffix)]
                if core in preserved_names:
                    return core
                if len(core) < 2:
                    continue
                return core
        return name

    def is_duplicate_name(name: str) -> bool:
        core_name = normalize_name(name)
        return any(normalize_name(existing_name) == core_name for existing_name in name_map)

    def merge_contained_festival(name: str, solar_date: Any) -> bool:
        """若公历/农历节日落在法定休假区间内，合并为“假期名 · 节日名”，避免同一长假拆成两条倒计时。"""
        try:
            festival_date = date.fromisoformat(solar_date)
        except (TypeError, ValueError):
            return False
        for holiday in name_map.values():
            if not holiday["is_legal_holiday"] or not holiday["is_off_day"]:
                continue
            try:
                start = date.fromisoformat(holiday["start_date"])
                end = date.fromisoformat(holiday["end_date"])
            except (TypeError, ValueError):
                continue
            if start <= festival_date <= end:
                names = holiday["name"].split(" · ")
                if not any(normalize_name(item) == normalize_name(name) for item in names):
                    holiday["name"] = f"{holiday['name']} · {name}"
                return True
        return False

    for festival_list in (lunar_festivals, solar_festivals):
        for f in festival_list:
            if not isinstance(f, dict):
                continue
            festival_name = f.get("name")
            solar_date = f.get("solar_date")
            festival_days_left = f.get("days_left")
            if (
                not isinstance(festival_name, str)
                or not festival_name
                or not solar_date
                or festival_days_left is None
            ):
                continue
            try:
                days_left = int(festival_days_left)
            except (TypeError, ValueError):
                continue
            if merge_contained_festival(festival_name, solar_date):
                continue
            if festival_name not in name_map and not is_duplicate_name(festival_name):
                name_map[festival_name] = {
                    "name": festival_name,
                    "start_date": solar_date,
                    "end_date": solar_date,
                    "duration": 1,
                    "days_left": days_left,
                    "is_legal_holiday": False,
                    "color": None,
                    "is_off_day": False,
                }

    # 先基于完整原名完成去重、合并与排序，最后统一截断名称，防止提前截断破坏词干匹配
    result = sorted(name_map.values(), key=lambda x: x["days_left"])
    for holiday in result:
        holiday["name"] = truncate_text(str(holiday["name"]), holiday_name_limit)
    return result[:10]
