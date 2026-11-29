"""业务计算服务模块。"""

import logging
import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app import __github_url__, __version__
from app.core.config import (
    SOLAR_TERM_SEASONS,
    PaydayConfig,
    TemplateRenderConfig,
    TextLimitsConfig,
    ThemesConfig,
)
from app.services.calendar import CalendarService, get_business_timezone, now_business
from app.services.compute_helpers import (
    _compute_data_freshness,
    _extract_news_date,
    compute_gold_price_payload,
    compute_payday_payload,
    compute_stock_indices_payload,
    merge_upcoming_holidays,
)

logger = logging.getLogger(__name__)


# 时区缩写映射表（映射到 UTC 偏移）
_TIMEZONE_ABBR_MAP: dict[str, timedelta] = {
    # 中国时区（本项目默认）
    "CST": timedelta(hours=8),  # 中国标准时间
    "CCT": timedelta(hours=8),  # 中国沿海时间
    "BJT": timedelta(hours=8),  # 北京时间
    # UTC 变体
    "UTC": timedelta(hours=0),
    "GMT": timedelta(hours=0),
    "Z": timedelta(hours=0),
    # 美国时区
    "EST": timedelta(hours=-5),  # 美国东部标准时间
    "EDT": timedelta(hours=-4),  # 美国东部夏令时间
    "CDT": timedelta(hours=-5),  # 美国中部夏令时间
    "MST": timedelta(hours=-7),  # 美国山地标准时间
    "MDT": timedelta(hours=-6),  # 美国山地夏令时间
    "PST": timedelta(hours=-8),  # 美国太平洋标准时间
    "PDT": timedelta(hours=-7),  # 美国太平洋夏令时间
    # 其他常见时区
    "JST": timedelta(hours=9),  # 日本标准时间
    "KST": timedelta(hours=9),  # 韩国标准时间
    "IST": timedelta(hours=5, minutes=30),  # 印度标准时间
    "AEST": timedelta(hours=10),  # 澳大利亚东部标准时间
    "AEDT": timedelta(hours=11),  # 澳大利亚东部夏令时间
}


def normalize_datetime(value: str, default_tz: timezone | None = None) -> str | None:
    """将各种格式的时间字符串规范化为 RFC3339 格式。

    支持的输入格式：
    - ISO 8601 / RFC3339: 2026-02-01T07:22:32+08:00
    - ISO 带 Z: 2026-02-01T07:22:32Z
    - 空格分隔: 2026-02-01 07:22:32
    - 带时区缩写: 2026-02-01 07:22:32 CST
    - 带 UTC/GMT 偏移: 2026-02-01 07:22 UTC+8, 2026-02-01 07:22 GMT+8
    - 带数字偏移: 2026-02-01 07:22 +0800, 2026-02-01 07:22 +08:00

    Args:
        value: 输入的时间字符串
        default_tz: 无时区信息时使用的默认时区，None 则使用业务时区

    Returns:
        RFC3339 格式字符串（如 2026-02-01T07:22:32+08:00），解析失败返回 None
    """
    if not value or not isinstance(value, str):
        return None

    value = value.strip()
    if not value:
        return None

    # 默认时区：使用业务时区的当前偏移
    if default_tz is None:
        biz_tz = get_business_timezone()
        offset = biz_tz.utcoffset(datetime.now(biz_tz))
        default_tz = timezone(offset if offset is not None else timedelta(hours=8))

    # 尝试直接解析 ISO 格式（处理 Z 结尾）
    try:
        normalized = value.replace("Z", "+00:00") if value.endswith("Z") else value
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return dt.isoformat(timespec="seconds")
    except ValueError:
        pass

    # 提取并移除时区缩写或 UTC 偏移
    tz_offset: timedelta | None = None
    clean_value = value

    # 匹配 UTC+8, UTC+08, GMT+8, GMT+08 等格式
    utc_gmt_match = re.search(r"\b(?:UTC|GMT)([+-])(\d{1,2})(?::?(\d{2}))?\s*$", value, re.IGNORECASE)
    if utc_gmt_match:
        sign = 1 if utc_gmt_match.group(1) == "+" else -1
        hours = int(utc_gmt_match.group(2))
        minutes = int(utc_gmt_match.group(3)) if utc_gmt_match.group(3) else 0
        tz_offset = timedelta(hours=sign * hours, minutes=sign * minutes)
        clean_value = value[: utc_gmt_match.start()].strip()
    else:
        # 匹配尾部数字偏移：+0800, +08:00, -05:00, +8
        offset_match = re.search(r"\s([+-])(\d{1,2})(?::?(\d{2}))?\s*$", value)
        if offset_match:
            sign = 1 if offset_match.group(1) == "+" else -1
            hours = int(offset_match.group(2))
            minutes = int(offset_match.group(3)) if offset_match.group(3) else 0
            tz_offset = timedelta(hours=sign * hours, minutes=sign * minutes)
            clean_value = value[: offset_match.start()].strip()
        else:
            # 匹配时区缩写（如 CST, EST, GMT）- 不区分大小写
            abbr_match = re.search(r"\b([A-Za-z]{2,5})\s*$", value, re.IGNORECASE)
            if abbr_match:
                abbr = abbr_match.group(1).upper()
                if abbr in _TIMEZONE_ABBR_MAP:
                    tz_offset = _TIMEZONE_ABBR_MAP[abbr]
                    clean_value = value[: abbr_match.start()].strip()

    # 尝试解析清理后的时间字符串
    datetime_patterns = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        # 增加更多常见格式
        "%Y-%m-%d %H:%M:%S.%f",  # 带毫秒
        "%Y/%m/%d %H:%M:%S.%f",  # 带毫秒（斜杠分隔）
        "%Y%m%d %H:%M:%S",  # 无分隔符日期
        "%Y%m%d%H%M%S",  # 完全无分隔符
        "%d/%m/%Y %H:%M:%S",  # 日/月/年格式
        "%d-%m-%Y %H:%M:%S",  # 日-月-年格式
    ]

    for pattern in datetime_patterns:
        try:
            dt = datetime.strptime(clean_value, pattern)
            # 应用时区
            if tz_offset is not None:
                dt = dt.replace(tzinfo=timezone(tz_offset))
            else:
                dt = dt.replace(tzinfo=default_tz)
            return dt.isoformat(timespec="seconds")
        except ValueError:
            continue

    # 所有格式都无法解析
    logger.warning("Failed to normalize datetime: %s", value)
    return None


class DomainDataAggregator:
    """从原始 API 响应中聚合领域数据。"""

    # 星期名称映射
    _WEEK_CN = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
    _WEEK_EN = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

    # 默认占位数据
    _DEFAULT_GUIDE_YI = ["摸鱼", "喝茶", "休息", "学习"]
    _DEFAULT_GUIDE_JI = ["加班", "开会", "焦虑", "提需求"]
    _DEFAULT_HISTORY = "历史上的今天，世界依然在运转。在这个平凡的日子里，你也可以选择不把事情放在心上。"
    _DEFAULT_NEWS = [
        {"num": 1, "text": "今日天气晴朗，适合摸鱼。"},
        {"num": 2, "text": "研究表明，适当休息有助于提高工作效率。"},
        {"num": 3, "text": "距离周末不远了，保持心态平和。"},
        {"num": 4, "text": "记得多喝水，保持身体健康。"},
        {"num": 5, "text": "工作中遇到困难时，深呼吸，放轻松。"},
    ]

    def __init__(
        self,
        text_limits: TextLimitsConfig | None = None,
        work_end_time: str | None = None,
        themes: ThemesConfig | None = None,
        payday: PaydayConfig | None = None,
    ) -> None:
        """使用外部文本长度限制及倒计时配置初始化聚合器。"""
        self._text_limits = text_limits or TextLimitsConfig()
        self._themes = themes or ThemesConfig()
        self._payday = payday or PaydayConfig()
        self._work_end_time = (
            TemplateRenderConfig(work_end_time=work_end_time)
            if work_end_time is not None
            else TemplateRenderConfig()
        ).work_end_time

    @staticmethod
    def _truncate(value: str, limit: int) -> str:
        """截断文本，省略号也计入配置的长度限制。"""
        if len(value) <= limit:
            return value
        if limit == 1:
            return "…"
        return f"{value[: limit - 1]}…"

    def _default_news(self) -> list[dict[str, Any]]:
        """返回符合单条长度和条数限制的默认新闻。"""
        return [
            {
                "num": item["num"],
                "text": self._truncate(str(item["text"]), self._text_limits.news_item),
            }
            for item in self._DEFAULT_NEWS[: self._text_limits.news_items]
        ]

    def aggregate(
        self, raw_data: dict[str, Any], now: datetime | None = None
    ) -> dict[str, Any]:
        """将原始 API 数据聚合为领域数据。

        Args:
            raw_data: 端点名称到所获取数据的映射字典。
                      值可为字典、列表或 None，具体取决于端点。
            now: 本次生成可选的业务时间快照。

        Returns:
            包含所有必需变量的完整模板上下文字典。
        """
        # 使用业务时区的当前时间（用于节假日/节气/周末判断）
        if now is None:
            now = now_business()

        # 计算各模块数据
        news_list = self._compute_news_list(raw_data)
        stock_indices = self._compute_stock_indices(raw_data)
        holidays = self._compute_holidays(now, raw_data)
        history = self._compute_history(raw_data)
        gold_price = self._compute_gold_price(raw_data)
        next_rest_day = self._compute_next_rest_day(now, raw_data)
        festivals = CalendarService.get_festivals(now.date())

        # 检测降级模式：当多个外部数据源都失败时
        is_fallback_mode = (
            news_list == self._default_news()  # 新闻使用默认值
            and (stock_indices is None or stock_indices.get("is_data_missing"))  # 股票数据缺失
            and history.get("content") == self._default_history_content()  # 趣味内容使用默认值
        )

        return {
            "date": self._compute_date(now, festivals),
            "theme": self._compute_theme(now, raw_data, festivals),
            "weekend": self._compute_weekend(now),
            "next_rest_day": next_rest_day,
            "off_work": self._compute_off_work(now, next_rest_day["is_today_off"]),
            "payday": self._compute_payday(now),
            **self._compute_progress(now),
            "solar_term": self._compute_solar_term(now),
            "guide": self._compute_guide(now),
            "history": history,
            "news_list": news_list,
            "news_meta": self._compute_news_meta(raw_data),
            "holidays": holidays,
            "kfc_content": self._compute_kfc(now, raw_data),
            "stock_indices": stock_indices,
            "gold_price": gold_price,
            "daily_english": self._compute_daily_english(raw_data),
            # 降级模式标志
            "is_fallback_mode": is_fallback_mode,
            # 项目元信息
            "version": f"v{__version__}",
            "github_url": __github_url__,
        }

    def _compute_stock_indices(self, raw_data: dict[str, Any]) -> dict[str, Any] | None:
        """计算模板所需的股票指数数据。"""
        return compute_stock_indices_payload(raw_data)

    def _compute_gold_price(self, raw_data: dict[str, Any]) -> dict[str, Any] | None:
        """计算模板所需的金价数据。"""
        return compute_gold_price_payload(raw_data, self._truncate)

    def _compute_kfc(self, now: datetime, raw_data: dict[str, Any]) -> dict[str, Any] | None:
        """仅在周四且有内容时生成 KFC 文案数据。

        Args:
            now: 当前日期时间。
            raw_data: 原始数据字典。

        Returns:
            KFC 文案字典或 None。
        """
        # 0=周一，……，3=周四
        if now.weekday() == 3:
            content = raw_data.get("kfc_copy")
            if content:
                text = self._truncate(str(content), self._text_limits.kfc_text)
                return {"title": "CRAZY THURSDAY", "sub_title": "V我50", "content": text}
        return None

    def _compute_daily_english(self, raw_data: dict[str, Any]) -> dict[str, Any] | None:
        """复制每日英语数据，并限制外部文本字段的长度。"""
        daily_english = raw_data.get("daily_english")
        if not isinstance(daily_english, dict):
            return None

        result = dict(daily_english)
        definition = result.get("definition")
        if isinstance(definition, str):
            result["definition"] = self._truncate(
                definition, self._text_limits.daily_english_definition
            )
        translation = result.get("translation")
        if isinstance(translation, str):
            result["translation"] = self._truncate(
                translation, self._text_limits.daily_english_translation
            )
        raw_collins = result.get("collins")
        if raw_collins is not None:
            if isinstance(raw_collins, bool):
                result["collins"] = None
            elif isinstance(raw_collins, int):
                result["collins"] = min(raw_collins, 5) if raw_collins > 0 else None
            elif isinstance(raw_collins, float):
                result["collins"] = (
                    min(int(raw_collins), 5)
                    if math.isfinite(raw_collins) and raw_collins >= 1
                    else None
                )
            elif isinstance(raw_collins, str):
                stripped = raw_collins.strip()
                result["collins"] = (
                    min(int(stripped), 5)
                    if stripped.isdigit() and int(stripped) > 0
                    else None
                )
            else:
                result["collins"] = None
        return result

    def _compute_theme(
        self,
        now: datetime,
        raw_data: dict[str, Any],
        festivals: dict[str, str | None],
    ) -> dict[str, str | None]:
        """使用同一业务日期，依次选择法定休假、当日节日、春节期间和节气季节。"""
        default: dict[str, str | None] = {"name": "default", "source": None, "kind": "default"}
        if not self._themes.enabled:
            return default

        today = now.date()
        mapping = self._themes.festival_themes
        raw_holidays = raw_data.get("holidays")
        if isinstance(raw_holidays, list):
            for holiday in raw_holidays:
                if not isinstance(holiday, dict):
                    continue
                name = holiday.get("name")
                if not isinstance(name, str) or name not in mapping:
                    continue
                off_value = holiday.get("is_off_day", True)
                is_off = (
                    off_value.lower() not in ["false", "0", ""]
                    if isinstance(off_value, str)
                    else off_value is None or bool(off_value)
                )
                if not is_off:
                    continue
                try:
                    start = date.fromisoformat(holiday["start_date"])
                    end = date.fromisoformat(holiday.get("end_date") or holiday["start_date"])
                except (KeyError, TypeError, ValueError):
                    continue
                if start <= today <= end:
                    return {"name": mapping[name], "source": name, "kind": "festival"}

        # tyme 的节日字符串带日期前缀，使用末尾名称，不使用经过长度截断的展示字段。
        for key in ("festival_lunar", "festival_solar"):
            festival = festivals.get(key)
            if isinstance(festival, str):
                name = festival.rsplit(" ", 1)[-1]
                if name in mapping:
                    return {"name": mapping[name], "source": name, "kind": "festival"}

        if "春节" in mapping and CalendarService.is_spring_festival_period(today):
            return {"name": mapping["春节"], "source": "春节", "kind": "festival"}

        if self._themes.season_themes:
            term = CalendarService.get_current_solar_term(today)
            season = SOLAR_TERM_SEASONS.get(term) if term is not None else None
            if season is not None:
                return {"name": season, "source": term, "kind": "season"}
        return default

    def _compute_date(
        self, now: datetime, festivals: dict[str, str | None] | None = None
    ) -> dict[str, Any]:
        """计算日期信息，包括农历数据。

        Args:
            now: 业务时区的当前日期时间。

        Returns:
            同时包含公历和农历数据的日期信息字典。
        """
        weekday = now.weekday()
        today = now.date()

        # 从 CalendarService 获取农历信息
        lunar_info = CalendarService.get_lunar_info(today)
        if festivals is None:
            festivals = CalendarService.get_festivals(today)

        return {
            "year_month": now.strftime("%Y.%m"),
            "day": str(now.day),
            "week_cn": self._WEEK_CN[weekday],
            "week_en": self._WEEK_EN[weekday],
            "lunar_year": lunar_info["lunar_year"],
            "lunar_date": lunar_info["lunar_date"],
            "zodiac": lunar_info["zodiac"],
            "constellation": CalendarService.get_constellation(today),
            "moon_phase": CalendarService.get_moon_phase(today),
            "festival_solar": self._truncate_holiday_name(festivals["festival_solar"]),
            "festival_lunar": self._truncate_holiday_name(festivals["festival_lunar"]),
            "legal_holiday": self._truncate_holiday_name(festivals["legal_holiday"]),
            "is_holiday": CalendarService.is_holiday(today),
        }

    def _truncate_holiday_name(self, value: Any) -> Any:
        """限制节假日名称长度，同时保留空值。"""
        if isinstance(value, str):
            return self._truncate(value, self._text_limits.holiday_name)
        return value

    def _compute_weekend(self, now: datetime) -> dict[str, int | bool]:
        """计算距离周末的天数。

        Args:
            now: 当前日期时间。

        Returns:
            包含距周末天数 days_left 和周末标记 is_weekend 的字典。
        """
        weekday = now.weekday()
        # 周六 = 5，周日 = 6
        is_weekend = weekday >= 5
        if is_weekend:
            days_left = 0
        else:
            days_left = 5 - weekday
        return {"days_left": days_left, "is_weekend": is_weekend}

    def _compute_next_rest_day(
        self, now: datetime, raw_data: dict[str, Any]
    ) -> dict[str, Any]:
        """按法定假期与补班安排寻找今天之后的下一个休息日。"""
        raw_holidays = raw_data.get("holidays")
        raw_workdays = raw_data.get("make_up_workdays")
        make_up_workdays = (
            {value for value in raw_workdays if isinstance(value, str)}
            if isinstance(raw_workdays, list)
            else set()
        )
        ranges: list[tuple[date, date, bool, str | None]] = []
        if isinstance(raw_holidays, list):
            for holiday in raw_holidays:
                if not isinstance(holiday, dict):
                    continue
                try:
                    start = date.fromisoformat(holiday["start_date"])
                    end = date.fromisoformat(holiday.get("end_date") or holiday["start_date"])
                except (KeyError, TypeError, ValueError):
                    continue
                off_value = holiday.get("is_off_day", True)
                is_off = (
                    off_value.lower() not in ["false", "0", ""]
                    if isinstance(off_value, str)
                    else off_value is None or bool(off_value)
                )
                name = holiday.get("name")
                ranges.append((start, end, is_off, name if isinstance(name, str) else None))

        def day_status(target: date) -> tuple[bool, str | None]:
            """依次采用 holiday-cn 休假、补班日期，再复用日历服务规则。"""
            matching = [entry for entry in ranges if entry[0] <= target <= entry[1]]
            for _, _, is_off, name in matching:
                if is_off:
                    return True, self._truncate_holiday_name(name)
            if target.isoformat() in make_up_workdays:
                return False, None
            if isinstance(raw_holidays, list):
                is_off, name = CalendarService.get_day_off_status(target)
                return is_off, self._truncate_holiday_name(name)
            # 无节假日数据时保持普通周末降级逻辑。
            return target.weekday() >= 5, None

        today = now.date()
        is_today_off, today_name = day_status(today)
        for days_left in range(1, 32):
            candidate = today + timedelta(days=days_left)
            is_off, name = day_status(candidate)
            if is_off:
                break
        else:
            # 限制检索范围；异常连续工作安排退回下一个普通周六。
            days_left = (5 - today.weekday()) % 7 or 7
            candidate = today + timedelta(days=days_left)
            name = None
        return {
            "date": candidate.isoformat(),
            "days_left": days_left,
            "is_today_off": is_today_off,
            "name": name,
            "today_name": today_name,
        }

    def _compute_off_work(self, now: datetime, is_today_off: bool) -> dict[str, Any] | None:
        """使用本次生成的业务时间快照计算下班倒计时。"""
        if is_today_off:
            return None
        hour, minute = (int(part) for part in self._work_end_time.split(":"))
        end = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now >= end:
            return {"done": True}
        minutes_left = math.ceil((end - now).total_seconds() / 60)
        return {
            "hours": minutes_left // 60,
            "minutes": minutes_left % 60,
            "end_time": self._work_end_time,
        }

    def _compute_payday(self, now: datetime) -> dict[str, Any] | None:
        """计算下一个发薪日倒计时；未启用时返回 None。"""
        return compute_payday_payload(self._payday, now.date())

    def _compute_progress(self, now: datetime) -> dict[str, float]:
        """计算周、月、年的进度百分比。

        Args:
            now: 业务时区的当前日期时间。

        Returns:
            包含 week_progress、month_progress、year_progress 的字典，值均在 [0.0, 100.0] 内。
        """
        now_ts = now.timestamp()

        week_start = (now - timedelta(days=now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        week_end = week_start + timedelta(days=7)

        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if now.month == 12:
            month_end = month_start.replace(year=now.year + 1, month=1)
        else:
            month_end = month_start.replace(month=now.month + 1)

        year_start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        year_end = year_start.replace(year=now.year + 1)

        def _calc_progress(start: datetime, end: datetime) -> float:
            """计算当前时间在指定时间段内的进度百分比。

            Args:
                start: 时间段起点。
                end: 时间段终点。

            Returns:
                0.0 到 100.0 之间、保留两位小数的进度值；无效时间段返回 0.0。
            """
            start_ts = start.timestamp()
            end_ts = end.timestamp()
            total = end_ts - start_ts
            if total <= 0:
                return 0.0
            elapsed = now_ts - start_ts
            value = round(elapsed / total * 100, 2)
            return min(100.0, max(0.0, value))

        return {
            "week_progress": _calc_progress(week_start, week_end),
            "month_progress": _calc_progress(month_start, month_end),
            "year_progress": _calc_progress(year_start, year_end),
        }

    def _compute_solar_term(self, now: datetime) -> dict[str, Any]:
        """通过 CalendarService 获取当日或下一个节气的信息。

        Args:
            now: 当前日期时间。

        Returns:
            节气信息字典。
        """
        return CalendarService.get_solar_term_info(now.date())

    def _compute_guide(self, now: datetime) -> dict[str, list[str]]:
        """通过 CalendarService 计算宜忌指南。

        Args:
            now: 当前日期时间。

        Returns:
            包含宜（yi）和忌（ji）列表的字典。
        """
        yi_ji = CalendarService.get_yi_ji(now.date())

        # 优先使用 CalendarService 数据，不可用时回退到默认值
        yi = yi_ji["yi"][:4] if yi_ji["yi"] else self._DEFAULT_GUIDE_YI[:2]
        ji = yi_ji["ji"][:4] if yi_ji["ji"] else self._DEFAULT_GUIDE_JI[:2]

        return {"yi": yi, "ji": ji}

    def _default_history_content(self) -> str:
        """返回符合单条长度限制的默认趣味兜底文案。"""
        return self._truncate(self._DEFAULT_HISTORY, self._text_limits.fun_content)

    def _compute_history(self, raw_data: dict[str, Any]) -> dict[str, str]:
        """提取用于展示的趣味内容。

        Args:
            raw_data: 包含 fun_content 键的原始数据字典。

        Returns:
            包含 title 和 content 键的字典；源数据提供有效 type 时也一并返回。
        """
        fun_content = raw_data.get("fun_content")
        if (
            fun_content
            and isinstance(fun_content, dict)
            and fun_content.get("type") != "default"
        ):
            raw_title = fun_content.get("title") or "🐟 摸鱼小贴士"
            raw_content = fun_content.get("content") or self._DEFAULT_HISTORY
            history = {
                "title": self._truncate(str(raw_title), self._text_limits.fun_content),
                "content": self._truncate(str(raw_content), self._text_limits.fun_content),
            }
            content_type = fun_content.get("type")
            if isinstance(content_type, str) and content_type:
                history["type"] = content_type
            return history
        return {
            "title": self._truncate("🐟 摸鱼小贴士", self._text_limits.fun_content),
            "content": self._default_history_content(),
        }

    def _compute_news_list(self, raw_data: dict[str, Any]) -> list[dict[str, Any]]:
        """提取或生成新闻列表。

        Args:
            raw_data: 原始 API 数据字典。

        Returns:
            新闻条目列表。
        """
        news_data = raw_data.get("news")
        # 获取器已将主源、公共实例和镜像响应统一为此封装结构。
        if isinstance(news_data, dict):
            data = news_data.get("data")
            if isinstance(data, dict):
                news_items = data.get("news")
                if isinstance(news_items, list):
                    return [
                        {
                            "num": i + 1,
                            "text": self._truncate(str(item), self._text_limits.news_item),
                        }
                        for i, item in enumerate(news_items[: self._text_limits.news_items])
                    ]
        return self._default_news()

    def _compute_news_meta(self, raw_data: dict[str, Any]) -> dict[str, Any]:
        """提取新闻 API 元数据。

        Args:
            raw_data: 原始 API 数据字典。

        Returns:
            新闻元数据字典。
        """
        news_data = raw_data.get("news")
        if isinstance(news_data, dict):
            data = news_data.get("data")
            if isinstance(data, dict):
                # 优先使用来源发布时间；API 刷新时间是上游的另一个字段。
                updated_str = data.get("updated") or data.get("api_updated")
                # 规范化为 RFC3339 格式
                normalized_updated = normalize_datetime(updated_str) if updated_str else None
                raw_ts = data.get("updated_at")
                if raw_ts is None or raw_ts == "":
                    raw_ts = data.get("api_updated_at")
                updated_at: int | None = None
                if raw_ts is not None and not isinstance(raw_ts, bool):
                    try:
                        updated_at = int(raw_ts)
                    except (TypeError, ValueError):
                        updated_at = None
                return {
                    "date": data.get("date") or "",
                    "updated": normalized_updated,
                    "updated_at": updated_at,
                }
        return {}

    def _compute_holidays(self, now: datetime, raw_data: dict[str, Any]) -> list[dict[str, Any]]:
        """整合法定节假日、农历节日与公历节日数据。"""
        today = now.date()
        legal_holidays = raw_data.get("holidays", [])

        solar_festivals = CalendarService.get_upcoming_solar_festivals(today)
        if not isinstance(solar_festivals, list):
            solar_festivals = []

        lunar_festivals = CalendarService.get_upcoming_lunar_festivals(today)
        if not isinstance(lunar_festivals, list):
            lunar_festivals = []

        return merge_upcoming_holidays(
            legal_holidays,
            solar_festivals,
            lunar_festivals,
            self._text_limits.holiday_name,
        )


class TemplateAdapter:
    """补齐默认值并整理输出结构的模板适配器。"""

    def __init__(self, text_limits: TextLimitsConfig | None = None) -> None:
        """使用与领域数据聚合相同的限制初始化适配器。"""
        self._text_limits = text_limits or TextLimitsConfig()

    def adapt(self, domain_data: dict[str, Any]) -> dict[str, Any]:
        """将领域数据适配为模板渲染数据。

        Args:
            domain_data: DomainDataAggregator 产出的领域数据。

        Returns:
            已补齐默认值的适配数据。
        """
        data = dict(domain_data)

        if not data.get("history"):
            data["history"] = {"title": "🐟 摸鱼小贴士", "content": DomainDataAggregator._DEFAULT_HISTORY}
        if not data.get("news_list"):
            data["news_list"] = DomainDataAggregator(self._text_limits)._default_news()
        if data.get("news_meta") is None:
            data["news_meta"] = {}
        if data.get("holidays") is None:
            data["holidays"] = []

        if data.get("daily_english") is None:
            data["daily_english"] = None

        for key in ("week_progress", "month_progress", "year_progress"):
            value = data.get(key, 0.0)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                data[key] = 0.0
                continue

            normalized = float(value)
            if not math.isfinite(normalized):
                data[key] = 0.0
                continue

            normalized = round(normalized, 2)
            if normalized < 0.0:
                normalized = 0.0
            elif normalized > 100.0:
                normalized = 100.0
            data[key] = normalized

        if "is_fallback_mode" not in data:
            news_list = data.get("news_list") or []
            history = data.get("history") or {}
            stock_indices = data.get("stock_indices")
            data["is_fallback_mode"] = (
                news_list == DomainDataAggregator._DEFAULT_NEWS
                and (stock_indices is None or stock_indices.get("is_data_missing"))
                and history.get("content") == DomainDataAggregator._DEFAULT_HISTORY
            )

        return data


class DataComputer:
    """基于同一个业务时间快照计算模板上下文与数据新鲜度。"""

    def __init__(
        self,
        aggregator: DomainDataAggregator | None = None,
        adapter: TemplateAdapter | None = None,
        text_limits: TextLimitsConfig | None = None,
        work_end_time: str | None = None,
        themes: ThemesConfig | None = None,
        payday: PaydayConfig | None = None,
    ) -> None:
        """初始化 DataComputer，可选传入聚合器和适配器。

        Args:
            aggregator: 领域数据聚合器实例。
            adapter: 模板适配器实例。
            text_limits: 外部文本的长度限制。
            work_end_time: 配置的工作日下班时间，使用业务时区，格式为 HH:MM。
            themes: 节日及节气季节的主题选择规则。
            payday: 可选发薪日倒计时规则。
        """
        self._aggregator = aggregator or DomainDataAggregator(
            text_limits=text_limits,
            work_end_time=work_end_time,
            themes=themes,
            payday=payday,
        )
        self._adapter = adapter or TemplateAdapter(text_limits=text_limits)

    def compute(
        self, raw_data: dict[str, Any], now: datetime | None = None
    ) -> dict[str, Any]:
        """根据原始数据计算模板上下文。

        Args:
            raw_data: 原始 API 数据字典。
            now: 本次生成可选的业务时间快照。

        Returns:
            模板上下文字典。
        """
        snapshot = now or now_business()
        domain_data = self._aggregator.aggregate(raw_data, now=snapshot)
        template_data = self._adapter.adapt(domain_data)
        template_data["data_freshness"] = _compute_data_freshness(raw_data, snapshot.date())
        return template_data

    @property
    def aggregator(self) -> DomainDataAggregator:
        """获取领域数据聚合器。"""
        return self._aggregator

    @property
    def adapter(self) -> TemplateAdapter:
        """获取模板适配器。"""
        return self._adapter


__all__ = [
    "DataComputer",
    "DomainDataAggregator",
    "TemplateAdapter",
    "_compute_data_freshness",
    "_extract_news_date",
    "normalize_datetime",
]
