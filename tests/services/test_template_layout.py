"""针对模板布局上下文分支的渲染测试。"""

import re
from pathlib import Path

import pytest

from app.services.compute import DataComputer
from app.services.renderer import ImageRenderer


TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "templates"


def _render(template_name: str, *, legacy: bool = False, **overrides: object) -> str:
    """使用完整且支持回退的上下文渲染正式模板。"""
    # Jinja 渲染只需环境缓存，不需要浏览器或 I/O。
    renderer = ImageRenderer.__new__(ImageRenderer)
    renderer._env_cache = {}
    env = renderer._get_jinja_env(str(TEMPLATES_DIR / template_name))
    data = DataComputer().compute({})
    if legacy:
        data.pop("next_rest_day")
        data.pop("off_work")
    data.update(overrides)
    return env.get_template(template_name).render(data)


@pytest.mark.parametrize("lunar_year", ["丙午", "丙午年"])
def test_cute_lunar_year_has_exactly_one_suffix(lunar_year: str) -> None:
    """接受带或不带中文“年”后缀的农历年份。"""
    data = DataComputer().compute({})
    date = {**data["date"], "lunar_year": lunar_year}

    html = _render("moyuren_cute.html", date=date)

    assert "丙午年" in html
    assert "年年" not in html


@pytest.mark.parametrize(
    ("template_name", "countdown"),
    [("moyuren.html", "距休息日还有"), ("moyuren_cute.html", "距休息 3 天")],
)
def test_templates_prefer_next_rest_day_and_show_off_work(
    template_name: str, countdown: str
) -> None:
    """优先使用休息日上下文，并显示工作日的下班倒计时。"""
    html = _render(
        template_name,
        weekend={"is_weekend": True, "days_left": 0},
        next_rest_day={
            "date": "2026-05-06",
            "days_left": 3,
            "is_today_off": False,
            "name": "劳动节",
            "today_name": None,
        },
        off_work={"hours": 2, "minutes": 15, "end_time": "18:00"},
    )

    assert countdown in html
    assert "距下班 2 小时 15 分" in html
    assert "周末啦" not in html
    assert "周末愉快" not in html


@pytest.mark.parametrize("template_name", ["moyuren.html", "moyuren_cute.html"])
def test_templates_show_named_rest_day_and_completed_workday(
    template_name: str,
) -> None:
    """提供相应数据时，显示当天法定节假日名称和已下班标记。"""
    html = _render(
        template_name,
        next_rest_day={
            "date": "2026-10-01",
            "days_left": 0,
            "is_today_off": True,
            "name": "国庆节",
            "today_name": "国庆节",
        },
        off_work={"done": True},
    )

    assert "国庆节快乐" in html
    assert "已下班" in html


@pytest.mark.parametrize("template_name", ["moyuren.html", "moyuren_cute.html"])
def test_templates_keep_legacy_weekend_context(template_name: str) -> None:
    """缺少新倒计时键的自定义上下文仍渲染旧分支。"""
    html = _render(template_name, legacy=True, weekend={"is_weekend": False, "days_left": 2})

    assert "距周末" in html
    assert "距下班" not in html


@pytest.mark.parametrize("template_name", ["moyuren.html", "moyuren_cute.html"])
def test_templates_hide_work_end_on_rest_days(template_name: str) -> None:
    """实际休息日的上下文隐藏两种下班状态。"""
    html = _render(
        template_name,
        next_rest_day={"is_today_off": True, "today_name": "国庆节"},
        off_work=None,
    )

    assert "国庆节快乐" in html
    assert "距下班" not in html
    assert "已下班" not in html


@pytest.mark.parametrize(
    ("template_name", "badge_class"),
    [
        ("moyuren.html", "off-work-wrap"),
        ("moyuren_cute.html", "off-work-badge font-cute"),
    ],
)
@pytest.mark.parametrize(
    ("off_work", "expected"),
    [
        ({"hours": 9, "minutes": 5, "end_time": "18:00"}, "距下班 9 小时 5 分"),
        ({"hours": 9, "minutes": 0, "end_time": "18:00"}, "距下班 9 小时"),
        ({"hours": 0, "minutes": 45, "end_time": "18:00"}, "距下班 45 分"),
        ({"hours": 0, "minutes": 0, "end_time": "18:00"}, "即将下班"),
        ({"done": True}, "已下班"),
        (None, None),
    ],
)
def test_off_work_text_uses_chinese_units(
    template_name: str,
    badge_class: str,
    off_work: dict[str, object] | None,
    expected: str | None,
) -> None:
    """使用中文单位和现有 CSS 类渲染各个倒计时分支。"""
    html = _render(template_name, off_work=off_work)
    badge = re.search(rf'<div class="{badge_class}">(.*?)</div>', html, re.DOTALL)

    if expected is None:
        assert badge is None
        return

    assert badge is not None
    text = badge.group(1).strip()
    assert text == expected
    assert "h " not in text
    assert "m" not in text
    assert "\n" not in text


@pytest.mark.parametrize(("raw_collins", "expected_stars"), [("4", "⭐⭐⭐⭐"), ("bad", None), (6, "⭐⭐⭐⭐⭐")])
def test_cute_daily_english_collins_string_or_invalid_never_crashes(
    raw_collins: object, expected_stars: str | None
) -> None:
    """moyuren_cute 模板对字符串或脏 collins 字段进行安全整数转换，绝不抛 TypeError。"""
    html = _render(
        "moyuren_cute.html",
        show_daily_english=True,
        daily_english={
            "word": "resilient",
            "phonetic": "/rɪˈzɪliənt/",
            "translation": "adj. 有韧性的",
            "definition": "able to recover quickly",
            "collins": raw_collins,
            "oxford": True,
            "tag": ["cet6"],
        },
    )
    assert "resilient" in html
    if expected_stars is None:
        assert "english-tag collins" not in html
    else:
        assert expected_stars in html


def test_cute_closed_stock_market_uses_neutral_flat_styling() -> None:
    """moyuren_cute 模板在休市状态下不得继续渲染红涨绿跌情绪底色。"""
    html = _render(
        "moyuren_cute.html",
        show_stock=True,
        stock_indices={
            "is_data_missing": False,
            "updated": "2026-02-07 15:00:00",
            "indices": [
                {
                    "name": "上证指数",
                    "price": "3300.00",
                    "change_pct": "+1.23%",
                    "trend": "up",
                    "is_trading_day": False,
                }
            ],
        },
    )
    assert 'class="stock-item stock-closed trend-flat"' in html
    assert 'class="stock-item trend-up"' not in html


def test_magazine_template_renders_gold_price_and_optional_daily_english() -> None:
    """moyuren.html 应支持展示黄金价格，并在启用 show_daily_english 时渲染每日英语卡片。"""
    html = _render(
        "moyuren.html",
        show_stock=True,
        show_daily_english=True,
        gold_price={
            "name": "今日金价",
            "price": "688.50",
            "recycle_price": "670.00",
            "unit": "元/克",
            "change_pct": None,
            "trend": "flat",
        },
        daily_english={
            "word": "serendipity",
            "phonetic": "/ˌserənˈdɪpəti/",
            "translation": "n. 意外发现珍奇事物的本领",
            "definition": "the occurrence of events by chance in a happy way",
            "collins": 3,
            "oxford": False,
            "tag": ["toefl"],
        },
    )
    assert "今日金价" in html
    assert "688.50" in html
    assert "回收 670.00" in html
    assert "serendipity" in html
    assert "托福" in html


def test_cute_template_renders_optional_news_when_enabled() -> None:
    """moyuren_cute.html 在启用 show_news 时应渲染新闻速览卡片，默认关闭时不渲染。"""
    sample_news = [{"num": "01", "text": "第一条摸鱼快讯"}]
    default_html = _render("moyuren_cute.html", news_list=sample_news)
    enabled_html = _render("moyuren_cute.html", show_news=True, news_list=sample_news)

    assert "第一条摸鱼快讯" not in default_html
    assert "📰 今日速览" in enabled_html
    assert "第一条摸鱼快讯" in enabled_html


def test_magazine_template_includes_intrinsic_main_row_layout_balancer() -> None:
    """moyuren.html 应包含基于固有高度的主内容区节假日裁剪与短新闻全宽网格回退逻辑。"""
    html = _render("moyuren.html")

    assert ".row-main.is-split-holiday" in html
    assert "const syncMainRowLayout = () => {" in html
    assert "holidayList.querySelectorAll('.holiday-item')" in html
    assert "newsCard.style.alignSelf = 'flex-start';" in html
