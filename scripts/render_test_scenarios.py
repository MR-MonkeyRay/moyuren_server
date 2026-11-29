#!/usr/bin/env python3
"""多场景版式回归渲染脚本：基于构造覆盖项渲染周末、节气、调休补班、长假与降级等测试图（不改写每日 JSON）。"""

import argparse
import asyncio
import copy
import logging
import sys
from pathlib import Path
from typing import Any

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).parent.parent))

from app.core.config import (
    DailyEnglishSource,
    FunContentSource,
    GoldPriceSource,
    HolidaySource,
    NewsSource,
    StockIndexSource,
    load_config,
)
from app.core.logging import setup_logging
from app.core.network import safe_exception_for_log
from app.services.browser import browser_manager
from app.services.calendar import init_timezones, now_business, today_business
from app.services.compute import DataComputer
from app.services.fetcher import DataFetcher
from app.services.fun_content import FunContentService
from app.services.gold_price import GoldPriceService
from app.services.holiday import HolidayService
from app.services.renderer import ImageRenderer
from app.services.stock_index import StockIndexService
from app.services.daily_english import DailyEnglishService, build_dict_backend

# 占位符，运行时替换为实际日期
_TODAY_PLACEHOLDER = "__TODAY__"


def get_today_str() -> str:
    """获取当前日期字符串（需在 init_timezones 之后调用）"""
    from app.services.calendar import now_business

    return now_business().strftime("%Y-%m-%d")


def replace_today_placeholder(data: Any, today_str: str) -> Any:
    """递归替换数据中的 __TODAY__ 占位符"""
    if isinstance(data, dict):
        return {k: replace_today_placeholder(v, today_str) for k, v in data.items()}
    elif isinstance(data, list):
        return [replace_today_placeholder(item, today_str) for item in data]
    elif isinstance(data, str) and data == _TODAY_PLACEHOLDER:
        return today_str
    return data


SCENARIOS: dict[str, dict[str, Any]] = {
    "weekday": {
        "description": "普通工作日（无特殊事件）",
        "overrides": {
            "weekend": {"days_left": 2, "is_weekend": False},
            "solar_term": {
                "name": "雨水",
                "name_en": "Rain Water",
                "days_left": 12,
                "date": "2026-02-19",
                "is_today": False,
            },
            "holidays": [],
            "kfc_content": None,
        },
    },
    "weekend": {
        "description": "周末",
        "overrides": {
            "weekend": {"days_left": 0, "is_weekend": True},
        },
    },
    "solar_term_today": {
        "description": "节气当日",
        "overrides": {
            "solar_term": {
                "name": "立春",
                "name_en": "Start of Spring",
                "days_left": 0,
                "date": _TODAY_PLACEHOLDER,
                "is_today": True,
            },
            "date": {"festival_solar": "立春"},
        },
    },
    "holiday_in_progress": {
        "description": "假期进行中",
        "overrides": {
            "holidays": [
                {
                    "name": "春节",
                    "start_date": _TODAY_PLACEHOLDER,
                    "end_date": "2026-02-23",
                    "duration": 9,
                    "days_left": 0,
                    "is_legal_holiday": True,
                    "is_off_day": True,
                }
            ]
        },
    },
    "makeup_workday": {
        "description": "补班日",
        "overrides": {
            "holidays": [
                {
                    "name": "春节（补班）",
                    "start_date": _TODAY_PLACEHOLDER,
                    "end_date": _TODAY_PLACEHOLDER,
                    "duration": 1,
                    "days_left": 0,
                    "is_legal_holiday": True,
                    "is_off_day": False,
                }
            ]
        },
    },
    "kfc_thursday": {
        "description": "疯狂星期四",
        "overrides": {
            "kfc_content": {
                "title": "CRAZY THURSDAY",
                "sub_title": "V我50",
                "content": "今天是疯狂星期四！V我50，请你吃炸鸡！工作再累也要犒劳自己，来份黄金脆皮鸡，外酥里嫩，一口下去烦恼全消！",
            }
        },
    },
    "stock_trading_day": {
        "description": "股票交易日",
        "overrides": {
            "stock_indices": {
                "indices": [
                    {
                        "code": "000001",
                        "name": "上证指数",
                        "price": 3268.45,
                        "change": 22.18,
                        "change_pct": 0.68,
                        "trend": "up",
                        "market": "A",
                        "is_trading_day": True,
                    },
                    {
                        "code": "399001",
                        "name": "深证成指",
                        "price": 10588.32,
                        "change": 45.67,
                        "change_pct": 0.43,
                        "trend": "up",
                        "market": "A",
                        "is_trading_day": True,
                    },
                ],
                "updated": "2026-02-05 10:30",
                "updated_at": 1770258600000,
                "trading_day": {"A": True, "HK": True, "US": False},
                "is_stale": False,
            }
        },
    },
    "stock_non_trading_day": {
        "description": "股票非交易日",
        "overrides": {
            "stock_indices": {
                "indices": [
                    {
                        "code": "000001",
                        "name": "上证指数",
                        "price": None,
                        "change": None,
                        "change_pct": None,
                        "trend": "flat",
                        "market": "A",
                        "is_trading_day": False,
                    }
                ],
                "updated": "2026-02-06 15:00",
                "updated_at": 1770361200000,
                "trading_day": {"A": False, "HK": False, "US": False},
                "is_stale": True,
            }
        },
    },
    "fallback_mode": {
        "description": "降级模式",
        "overrides": {"is_fallback_mode": True},
    },
    "lunar_festival": {
        "description": "农历节日",
        "overrides": {"date": {"festival_lunar": "元宵节"}},
    },
    "legal_holiday_today": {
        "description": "法定节假日当天",
        "overrides": {"date": {"legal_holiday": "春节", "is_holiday": True}},
    },
}

MIXED_OVERRIDES = {
    "weekend": {
        "days_left": 0,
        "is_weekend": True,
    },
    "solar_term": {
        "name": "立春",
        "name_en": "Beginning of Spring",
        "days_left": 0,
        "date": _TODAY_PLACEHOLDER,
        "is_today": True,
    },
    "holidays": [
        {
            "name": "春节（补班）",
            "start_date": _TODAY_PLACEHOLDER,
            "end_date": _TODAY_PLACEHOLDER,
            "duration": 1,
            "days_left": 0,
            "is_legal_holiday": True,
            "color": "#E67E22",
            "is_off_day": False,
        },
        {
            "name": "春节",
            "start_date": _TODAY_PLACEHOLDER,
            "end_date": "2026-02-08",
            "duration": 8,
            "days_left": 0,
            "is_legal_holiday": True,
            "color": "#E67E22",
            "is_off_day": True,
        },
        {
            "name": "清明节",
            "start_date": "2026-04-04",
            "end_date": "2026-04-06",
            "duration": 3,
            "days_left": 62,
            "is_legal_holiday": True,
            "color": "#E67E22",
            "is_off_day": True,
        },
        {
            "name": "劳动节",
            "start_date": "2026-05-01",
            "end_date": "2026-05-05",
            "duration": 5,
            "days_left": 89,
            "is_legal_holiday": True,
            "color": "#E67E22",
            "is_off_day": True,
        },
    ],
}


def parse_args() -> argparse.Namespace:
    """解析渲染测试场景脚本的命令行参数。

    Returns:
        解析后的命令行命名空间。
    """
    parser = argparse.ArgumentParser(
        description="渲染指定版式测试场景图片（不传参数时默认渲染周末+节气+补班+长假组合场景）"
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--scenario", choices=list(SCENARIOS.keys()), help="仅渲染指定的单一测试场景"
    )
    group.add_argument("--all", action="store_true", help="依次渲染全部内置测试场景")
    group.add_argument("--list", action="store_true", help="打印所有可用测试场景名称与说明后退出")
    return parser.parse_args()


def print_scenario_list() -> None:
    """将所有可用渲染测试场景打印到标准输出。"""
    print("可用场景：")
    for name, data in SCENARIOS.items():
        print(f"  - {name}: {data['description']}")


def apply_scenario_overrides(base_data: dict, overrides: dict) -> dict:
    """将指定场景覆盖项合并到基础模板数据中。

    Args:
        base_data: 从真实服务计算得到的基础模板数据。
        overrides: 场景定义中的覆盖字段，支持嵌套字典递归合并。

    Returns:
        合并场景覆盖后的新模板数据，不会修改传入的基础数据。
    """
    data = copy.deepcopy(base_data)

    def merge_dict(target: dict, patch: dict) -> dict:
        """递归合并场景补丁到目标字典。

        Args:
            target: 当前要写入覆盖值的目标字典。
            patch: 当前层级的覆盖字段。

        Returns:
            合并后的目标字典。
        """
        for key, value in patch.items():
            if isinstance(value, dict) and isinstance(target.get(key), dict):
                target[key] = merge_dict(target[key], value)
            else:
                target[key] = value
        return target

    return merge_dict(data, overrides)


async def get_base_template_data(
    data_fetcher: DataFetcher | None,
    holiday_service: HolidayService,
    fun_content_service: FunContentService | None,
    stock_index_service: StockIndexService | None,
    gold_price_service: GoldPriceService | None,
    daily_english_service: DailyEnglishService | None,
    data_computer: DataComputer,
    logger: logging.Logger,
    proxy_url: str | None = None,
) -> dict[str, Any]:
    """获取并计算一份可用于测试场景覆盖的基础模板数据。

    Args:
        data_fetcher: 聚合新闻等基础接口数据的数据获取器。
        holiday_service: 节假日服务。
        fun_content_service: 趣味内容服务。
        stock_index_service: 股票指数服务；为 ``None`` 时跳过股票数据。
        gold_price_service: 金价服务；为 ``None`` 时跳过金价数据。
        daily_english_service: 每日英语服务；为 ``None`` 时跳过英语数据。
        data_computer: 将原始数据转换为模板上下文的数据计算器。
        logger: 用于记录非关键数据获取失败的日志对象。

    Returns:
        已经经过 ``DataComputer`` 计算的模板上下文字典。
    """
    raw_data: dict[str, Any] = {"news": await data_fetcher.fetch() if data_fetcher else None}
    raw_data["make_up_workdays"] = []

    try:
        holidays = await holiday_service.fetch_holidays()
        raw_data["holidays"] = holidays if holidays is not None else []
        raw_data["make_up_workdays"] = holiday_service.make_up_workdays
        if holidays is None:
            logger.warning("获取节假日失败，使用默认空列表")
    except Exception as e:
        logger.warning("获取节假日失败: %s", safe_exception_for_log(e, proxy_url))
        raw_data["holidays"] = []

    raw_data["fun_content"] = None
    if fun_content_service:
        try:
            fun_content = await fun_content_service.fetch_content(today_business())
            raw_data["fun_content"] = fun_content
        except Exception as e:
            logger.warning("获取趣味内容失败: %s", safe_exception_for_log(e, proxy_url))

    raw_data["kfc_copy"] = None

    # 获取股票指数数据
    raw_data["stock_indices"] = None
    if stock_index_service:
        try:
            stock_indices = await stock_index_service.fetch_indices()
            raw_data["stock_indices"] = stock_indices
            logger.info("获取到 %s 条股票指数数据", len(stock_indices.get("items", [])))
        except Exception as e:
            logger.warning("获取股票指数失败: %s", safe_exception_for_log(e, proxy_url))

    # 获取金价数据
    raw_data["gold_price"] = None
    if gold_price_service:
        try:
            gold_price = await gold_price_service.fetch_gold_price()
            raw_data["gold_price"] = gold_price
            if gold_price:
                logger.info("获取到金价数据: %s", gold_price.get("today_price"))
        except Exception as e:
            logger.warning("获取金价数据失败: %s", safe_exception_for_log(e, proxy_url))

    # 获取每日英语数据
    raw_data["daily_english"] = None
    if daily_english_service:
        try:
            await daily_english_service.ensure_ready()
            daily_english = await daily_english_service.fetch_daily_word()
            raw_data["daily_english"] = dict(daily_english) if daily_english else None
            if daily_english:
                logger.info("获取到每日英语数据: %s", daily_english.get("word"))
        except Exception as e:
            logger.warning("获取每日英语数据失败: %s", safe_exception_for_log(e, proxy_url))

    return data_computer.compute(raw_data)


def build_output_filename(scenario_name: str | None, timestamp: str) -> str:
    """根据场景名和时间戳构造测试图片文件名。

    Args:
        scenario_name: 场景名；为 ``None`` 时生成通用测试文件名。
        timestamp: 已格式化的时间戳字符串。

    Returns:
        测试图片输出文件名。
    """
    if scenario_name:
        return f"moyuren_test_{scenario_name}_{timestamp}.jpg"
    return f"moyuren_test_{timestamp}.jpg"


async def render_scenario(
    scenario_name: str | None,
    template_data: dict[str, Any],
    image_renderer: ImageRenderer,
    images_dir: str,
    logger: logging.Logger,
) -> Path:
    """渲染单个测试场景并重命名输出文件。

    Args:
        scenario_name: 当前场景名；为 ``None`` 时使用默认测试文件名。
        template_data: 传给模板渲染器的上下文数据。
        image_renderer: 图片渲染服务实例。
        images_dir: 渲染输出目录。
        logger: 用于记录输出路径或缺失文件警告的日志对象。

    Returns:
        最终测试图片的路径。
    """
    filename = await image_renderer.render(template_data)
    timestamp = now_business().strftime("%Y%m%d_%H%M%S")
    output_name = build_output_filename(scenario_name, timestamp)

    source_path = Path(images_dir) / filename
    target_path = Path(images_dir) / output_name
    if source_path.exists():
        source_path.replace(target_path)
    else:
        logger.warning("未找到渲染输出文件: %s", source_path)
        target_path = source_path
        output_name = filename

    logger.info("测试图片已生成: %s", output_name)
    return target_path


async def main() -> None:
    """生成模拟特殊场景的测试图片"""
    args = parse_args()
    if args.list:
        print_scenario_list()
        return

    # 加载配置
    config = load_config()
    logger = setup_logging(config.logging, logger_name="render_test")
    proxy_url = config.network.proxy_url
    browser_manager.configure(logger, proxy_url=proxy_url)
    stock_index_service = None
    try:
        # 初始化时区
        init_timezones(
            business_tz=config.timezone.business, display_tz=config.timezone.display
        )

        # 确保目录存在
        cache_dir = Path(config.paths.cache_dir)
        (cache_dir / "images").mkdir(parents=True, exist_ok=True)
        (cache_dir / "holidays").mkdir(parents=True, exist_ok=True)

        # 初始化各服务
        news_source = config.get_source(NewsSource)
        data_fetcher: DataFetcher | None = None
        if news_source:
            data_fetcher = DataFetcher(
                source=news_source,
                logger=logger,
                proxy_url=proxy_url,
                ghproxy_urls=config.network.ghproxy_urls,
                instances=config.instances,
            )
        holiday_cache_dir = cache_dir / "holidays"
        holiday_source = config.get_source(HolidaySource)
        holiday_service = HolidayService(
            logger=logger,
            cache_dir=holiday_cache_dir,
            ghproxy_urls=config.network.ghproxy_urls,
            timeout_sec=holiday_source.timeout_sec if holiday_source else 10,
            proxy_url=proxy_url,
        )
        fun_content_source = config.get_source(FunContentSource)
        fun_content_service: FunContentService | None = None
        if fun_content_source:
            fun_content_service = FunContentService(
                fun_content_source, proxy_url=proxy_url, instances=config.instances
            )
        data_computer = DataComputer(
            text_limits=config.templates.config.text_limits,
            work_end_time=config.templates.config.work_end_time,
            themes=config.templates.config.themes,
            payday=getattr(config.templates.config, "payday", None),
        )

        # 初始化股票指数服务
        stock_index_service = None
        stock_index_source = config.get_source(StockIndexSource)
        if stock_index_source:
            stock_index_service = StockIndexService(
                stock_index_source, proxy_url=proxy_url
            )

        # 初始化金价服务
        gold_price_service = None
        gold_price_source = config.get_source(GoldPriceSource)
        if gold_price_source:
            gold_price_service = GoldPriceService(
                gold_price_source, proxy_url=proxy_url, instances=config.instances
            )

        # 若配置存在则初始化每日英语服务
        daily_english_service = None
        daily_english_source = config.get_source(DailyEnglishSource)
        if daily_english_source and daily_english_source.enabled:
            dict_backend = build_dict_backend(
                cfg=daily_english_source.backend,
                cache_dir=config.paths.cache_dir,
                ghproxy_urls=config.network.ghproxy_urls,
                logger=logger,
                proxy_url=proxy_url,
            )
            daily_english_service = DailyEnglishService(
                config=daily_english_source,
                backend=dict_backend,
                logger=logger,
                proxy_url=proxy_url,
            )

        # 获取模板配置
        templates_config = config.get_templates_config()

        image_renderer = ImageRenderer(
            templates_config=templates_config,
            images_dir=str(cache_dir / "images"),
            render_config=config.templates.config,
            logger=logger,
            proxy_url=proxy_url,
        )

        logger.info("开始生成测试场景图片...")

        # 获取当前日期（时区初始化后）
        today_str = get_today_str()

        base_template_data = await get_base_template_data(
            data_fetcher=data_fetcher,
            holiday_service=holiday_service,
            fun_content_service=fun_content_service,
            stock_index_service=stock_index_service,
            gold_price_service=gold_price_service,
            daily_english_service=daily_english_service,
            data_computer=data_computer,
            logger=logger,
            proxy_url=proxy_url,
        )

        if args.all:
            for scenario_name, scenario_data in SCENARIOS.items():
                logger.info("渲染场景: %s", scenario_name)
                overrides = replace_today_placeholder(
                    scenario_data["overrides"], today_str
                )
                scenario_template = apply_scenario_overrides(
                    base_template_data,
                    overrides,
                )
                image_path = await render_scenario(
                    scenario_name,
                    scenario_template,
                    image_renderer,
                    str(cache_dir / "images"),
                    logger,
                )
                print(f"\n✅ 场景 {scenario_name} 已生成: {image_path.absolute()}")
                print(f"说明: {scenario_data['description']}")
            return

        if args.scenario:
            scenario_data = SCENARIOS[args.scenario]
            overrides = replace_today_placeholder(scenario_data["overrides"], today_str)
            scenario_template = apply_scenario_overrides(
                base_template_data,
                overrides,
            )
            image_path = await render_scenario(
                args.scenario,
                scenario_template,
                image_renderer,
                str(cache_dir / "images"),
                logger,
            )
            print(f"\n✅ 场景 {args.scenario} 已生成: {image_path.absolute()}")
            print(f"说明: {scenario_data['description']}")
            return

        mixed_overrides = replace_today_placeholder(MIXED_OVERRIDES, today_str)
        mixed_template = apply_scenario_overrides(base_template_data, mixed_overrides)
        logger.info("已覆盖测试数据：当日周末、当日节气、当日假日/补班")
        image_path = await render_scenario(
            None,
            mixed_template,
            image_renderer,
            str(cache_dir / "images"),
            logger,
        )

        print(f"\n✅ 测试图片已生成: {image_path.absolute()}")
        print("\n模拟场景：")
        print("  - 当日周末：🎉 周末愉快，摸鱼无罪！")
        print("  - 当日节气：今日 立春，顺应天时")
        print("  - 当日补班：😭 补班中")
        print("  - 当日假期：🥳 假期中")
    finally:
        if stock_index_service is not None:
            try:
                await stock_index_service.close()
            except Exception as e:
                logger.warning(
                    "Failed to close stock index service: %s", safe_exception_for_log(e)
                )
        try:
            await browser_manager.shutdown()
        except Exception as e:
            logger.warning(
                "Failed to shutdown browser manager: %s", safe_exception_for_log(e)
            )


if __name__ == "__main__":
    asyncio.run(main())
