"""使用真实浏览器回归测试杂志模板左下角大面积空白修复。"""

import asyncio
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from playwright.async_api import async_playwright

from app.core.config import (
    TemplateItemConfig,
    TemplateRenderConfig,
    TemplatesConfig,
    ViewportConfig,
)
from app.services.browser import browser_manager
from app.services.compute import DataComputer
from app.services.preview_sample import sample_raw_data
from app.services.renderer import ImageRenderer

pytestmark = pytest.mark.e2e

REPO_ROOT = Path(__file__).resolve().parents[2]
FIVE_STOCKS: list[dict[str, Any]] = [
    {
        "name": "上证指数",
        "price": "3,611.82",
        "change_pct": "+0.15%",
        "trend": "up",
        "is_trading_day": True,
    },
    {
        "name": "深证成指",
        "price": "10,810.46",
        "change_pct": "-0.03%",
        "trend": "down",
        "is_trading_day": True,
    },
    {
        "name": "创业板指",
        "price": "2,423.91",
        "change_pct": "-0.82%",
        "trend": "down",
        "is_trading_day": True,
    },
    {
        "name": "恒生指数",
        "price": "22,713.13",
        "change_pct": "+0.08%",
        "trend": "up",
        "is_trading_day": True,
    },
    {
        "name": "道琼斯",
        "price": "50,774.94",
        "change_pct": "--",
        "trend": "flat",
        "is_trading_day": False,
    },
]


async def _chromium_is_installed() -> bool:
    """检查 Playwright 配置的 Chromium 可执行文件是否存在。"""
    playwright = await async_playwright().start()
    try:
        return Path(playwright.chromium.executable_path).is_file()
    finally:
        await playwright.stop()


def _build_offline_renderer(
    tmp_path: Path, *, show_news: bool = True
) -> tuple[ImageRenderer, TemplateItemConfig]:
    """创建离线使用本地字体包的杂志模板渲染器。"""
    item = TemplateItemConfig(
        name="moyuren",
        path=str(REPO_ROOT / "templates" / "moyuren.html"),
        viewport=ViewportConfig(width=794, height=1123),
        show_kfc=True,
        show_stock=True,
        show_daily_english=False,
        show_news=show_news,
    )
    templates_config = TemplatesConfig(default="moyuren", items=[item])
    render_config = TemplateRenderConfig(
        device_scale_factor=1,
        jpeg_quality=85,
        use_china_cdn=False,
        local_fonts_dir=str(REPO_ROOT / "templates" / "fonts"),
        remote_font_fallback=False,
        remote_resource_cache_enabled=False,
        allowed_resource_hosts=[],
    )
    renderer = ImageRenderer(
        templates_config=templates_config,
        images_dir=str(tmp_path / "images"),
        render_config=render_config,
        logger=logging.getLogger(__name__),
    )
    return renderer, item


async def _measure_main_row(
    renderer: ImageRenderer,
    item: TemplateItemConfig,
    data: dict[str, Any],
) -> dict[str, Any]:
    """在真实 Chromium 页面中渲染模板并测量主内容区几何指标。"""
    html = renderer._render_template(data, item)
    page = await browser_manager.create_page(
        {
            "width": item.viewport.width,
            "height": item.viewport.height,
            "device_scale_factor": 1,
        }
    )
    try:
        await renderer._install_resource_cache_routes(page, persist_cache=False)
        await page.set_content(html, wait_until="domcontentloaded")
        await renderer._wait_for_render_ready(page, item.name)
        await renderer._fit_viewport_to_content(page, item.viewport, item.name)
        result: dict[str, Any] = await page.evaluate(
            """() => {
                const rowMain = document.querySelector('.row-main');
                const newsCard = document.querySelector('.news-card');
                const marketCard = document.querySelector('.market-card');
                const holidayCard = document.querySelector('.holiday-card');
                const newsItems = Array.from(
                    document.querySelectorAll('.news-item, .news-empty')
                );
                const lastNews = newsItems.length
                    ? newsItems[newsItems.length - 1].getBoundingClientRect()
                    : null;
                const newsFooter = document.querySelector('.news-footer')?.getBoundingClientRect();
                const newsRect = newsCard ? newsCard.getBoundingClientRect() : null;
                const marketRect = marketCard ? marketCard.getBoundingClientRect() : null;
                const holidayRect = holidayCard ? holidayCard.getBoundingClientRect() : null;
                const allHolidays = Array.from(document.querySelectorAll('.holiday-item'));
                const visibleHolidays = allHolidays.filter(
                    el => getComputedStyle(el).display !== 'none'
                );
                const bottomRef = newsFooter
                    ? newsFooter.top
                    : (newsRect ? newsRect.bottom - 20 : null);
                return {
                    isSplitHoliday: Boolean(
                        rowMain && rowMain.classList.contains('is-split-holiday')
                    ),
                    totalHolidays: allHolidays.length,
                    visibleHolidays: visibleHolidays.length,
                    blankInNewsCard:
                        lastNews && bottomRef !== null
                            ? bottomRef - lastNews.bottom
                            : null,
                    newsBottom: newsRect ? newsRect.bottom : null,
                    newsWidth: newsRect ? newsRect.width : null,
                    marketBottom: marketRect ? marketRect.bottom : null,
                    holidayBottom: holidayRect ? holidayRect.bottom : null,
                    holidayWidth: holidayRect ? holidayRect.width : null,
                };
            }"""
        )
        return result
    finally:
        await browser_manager.release_page(page)


@pytest.mark.asyncio
async def test_magazine_template_eliminates_bottom_left_whitespace(
    tmp_path: Path,
) -> None:
    """验证 15 条新闻双列裁剪、短新闻全宽网格回退及隐藏新闻三种模式均无左下角大面积空白。"""
    if not await _chromium_is_installed():
        if os.getenv("MOYUREN_REQUIRE_E2E_BROWSER") == "1":
            pytest.fail("Playwright Chromium is required in CI but not installed")
        pytest.skip("Playwright Chromium is not installed")

    now = datetime(2026, 11, 30, 8, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    base_data = DataComputer().compute(sample_raw_data(now), now=now)
    base_data["stock_indices"] = {
        **base_data["stock_indices"],
        "indices": FIVE_STOCKS,
    }
    assert len(base_data["holidays"]) == 10

    await asyncio.wait_for(browser_manager.warmup(), timeout=60.0)
    try:
        renderer, item = _build_offline_renderer(tmp_path, show_news=True)

        # 1) 15 条单行短新闻 + 5 指数 + 金价 + 10 节假日：右列自动裁剪节假日，左列无大面积空白
        short_15_data = {
            **base_data,
            "news_list": [
                {"num": idx, "text": f"第 {idx} 条简短摸鱼快讯：今天适合准点下班。"}
                for idx in range(1, 16)
            ],
        }
        stacked_metrics = await _measure_main_row(renderer, item, short_15_data)
        assert stacked_metrics["isSplitHoliday"] is False
        assert stacked_metrics["totalHolidays"] == 10
        assert 2 <= stacked_metrics["visibleHolidays"] < 10
        assert stacked_metrics["blankInNewsCard"] is not None
        assert stacked_metrics["blankInNewsCard"] <= 24
        assert abs(stacked_metrics["newsBottom"] - stacked_metrics["holidayBottom"]) <= 2

        # 2) 4 条短新闻（预览/降级短列表）+ 5 指数 + 金价：假期卡转为全宽双列网格，避免左列被大幅拉长
        split_metrics = await _measure_main_row(renderer, item, base_data)
        assert split_metrics["isSplitHoliday"] is True
        assert split_metrics["visibleHolidays"] == 6
        assert abs(split_metrics["newsBottom"] - split_metrics["marketBottom"]) <= 2
        assert split_metrics["holidayWidth"] > split_metrics["newsWidth"] * 1.5
        assert split_metrics["blankInNewsCard"] is not None
        assert split_metrics["blankInNewsCard"] <= 150

        # 3) 关闭新闻模块（show_news=False）：不裁剪节假日列表，也不启用全宽分拆类名
        no_news_renderer, no_news_item = _build_offline_renderer(
            tmp_path, show_news=False
        )
        no_news_metrics = await _measure_main_row(
            no_news_renderer, no_news_item, short_15_data
        )
        assert no_news_metrics["isSplitHoliday"] is False
        assert no_news_metrics["visibleHolidays"] == 10
    finally:
        await browser_manager.shutdown()
