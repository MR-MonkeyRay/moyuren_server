"""全局终审（Overall Review）跨模块边界回归测试。"""

import contextvars
from datetime import date, datetime
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest
import respx

from app.api.v1.moyuren import router as moyuren_router
from app.core.config import (
    NewsSource,
    TemplateItemConfig,
    TemplateRenderConfig,
    TemplatesConfig,
    ViewportConfig,
    load_config,
)
from app.models.schemas import DailyDataFile, GoldPriceSchema, MoyurenDetailResponse
from app.services.browser import BrowserManager
from app.services.compute import DataComputer
from app.services.fetcher import _NEWS_STATIC_CDN_URLS, CachedDataFetcher
from app.services.holiday import refresh_holidays_for_date
from app.services.renderer import ImageRenderer, _active_render_degraded

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
@respx.mock
async def test_cached_data_fetcher_threads_target_date_to_static_mirror(tmp_path: Path) -> None:
    """CachedDataFetcher.get(target_date=...) 回退静态镜像时严格按快照日期请求。"""
    source = NewsSource(url="https://primary.example/v2/60s", timeout_sec=3)
    fetcher = CachedDataFetcher(
        source=source,
        logger=logging.getLogger("test.fetcher.snapshot"),
        cache_dir=tmp_path,
    )
    snap_date = date(2026, 2, 4)
    respx.get("https://primary.example/v2/60s").mock(return_value=httpx.Response(503))
    mirror_url = _NEWS_STATIC_CDN_URLS[0].format(date=snap_date.isoformat())
    mirror_route = respx.get(mirror_url).mock(
        return_value=httpx.Response(
            200,
            json={
                "date": snap_date.isoformat(),
                "news": ["快照日新闻一", "快照日新闻二"],
                "updated": "2026-02-04 08:00:00",
                "updated_at": 1770163200000,
            },
        )
    )

    result = await fetcher.get(target_date=snap_date)
    assert mirror_route.called
    assert result is not None
    assert result["news"]["data"]["date"] == "2026-02-04"


def test_unknown_template_with_conditional_headers_returns_404_not_304(
    tmp_path: Path,
) -> None:
    """对未知模板发起带 If-None-Match 的 GET/HEAD 请求必须返回 404（使用独立测试应用实例）。"""
    cfg = load_config("config.yaml")
    cfg.paths.cache_dir = str(tmp_path)
    data_dir = tmp_path / "data"
    images_dir = tmp_path / "images"
    data_dir.mkdir(parents=True)
    images_dir.mkdir(parents=True)
    img_name = "moyuren_20260202_070000.jpg"
    (images_dir / img_name).write_bytes(bytes.fromhex("ffd8ffd9"))

    daily = DailyDataFile(
        date="2026-02-02",
        updated="2026/02/02 07:00:00",
        updated_at=1769986800000,
        images={"moyuren": img_name},
    )
    daily.save_atomic(data_dir / "2026-02-02.json")

    isolated_app = FastAPI()
    isolated_app.include_router(moyuren_router)
    isolated_app.state.config = cfg

    client = TestClient(isolated_app, raise_server_exceptions=False)
    for method in ("GET", "HEAD"):
        resp = client.request(
            method,
            "/api/v1/moyuren?date=2026-02-02&encode=json&template=nonexistent",
            headers={"If-None-Match": '"1769986800000"'},
        )
        assert resp.status_code == 404


def test_post_holiday_makeup_workday_resolves_spring_festival_not_qingming() -> None:
    """节后调休补班日（如 2026-02-28）刷新旧缓存时归属春节而非下一个远期清明节。"""
    cached_holidays = [
        {
            "name": "春节",
            "start_date": "2026-02-15",
            "end_date": "2026-02-23",
            "duration": 9,
            "days_left": 5,
            "is_off_day": True,
        },
        {
            "name": "清明节",
            "start_date": "2026-04-04",
            "end_date": "2026-04-06",
            "duration": 3,
            "days_left": 53,
            "is_off_day": True,
        },
    ]
    refreshed = refresh_holidays_for_date(
        cached_holidays,
        date(2026, 2, 28),
        make_up_workdays=["2026-02-28"],
    )
    assert refreshed[0]["name"] == "春节（补班）"
    assert refreshed[0]["is_off_day"] is False


def test_gold_price_schema_preserves_change_pct_and_yesterday_price() -> None:
    """GoldPriceSchema 与 MoyurenDetailResponse 完整保留可选日涨跌幅与昨收价字段。"""
    gold = GoldPriceSchema.model_validate(
        {
            "today_price": "786.50",
            "sell_price": "780.20",
            "unit": "元/克",
            "change_pct": 1.25,
            "yesterday_price": "776.80",
        }
    )
    assert gold.change_pct == 1.25
    assert gold.yesterday_price == "776.80"

    detail = MoyurenDetailResponse.model_validate(
        {
            "date": "2026-02-02",
            "updated": "2026/02/02 07:00:00",
            "updated_at": 1769986800000,
            "image": "https://example.com/static/a.jpg",
            "weekday": "星期一",
            "lunar_date": "腊月十五",
            "is_crazy_thursday": False,
            "gold_price": gold.model_dump(),
        }
    )
    assert detail.gold_price is not None
    assert detail.gold_price.change_pct == 1.25


@pytest.mark.asyncio
async def test_browser_release_timeout_ignores_superseded_browser_and_updates_is_ready() -> None:
    """旧浏览器实例页面关闭超时不污染已重建的新浏览器实例，且 is_ready 感知断连标记。"""
    from playwright.async_api import Browser

    mgr = BrowserManager()
    old_browser = MagicMock(spec=Browser)
    old_browser.is_connected.return_value = True
    new_browser = MagicMock(spec=Browser)
    new_browser.is_connected.return_value = True

    mgr._browser = new_browser
    mgr._browser_disconnected = False
    mgr._active_pages = 1
    assert mgr.is_ready is True

    stale_page = MagicMock()
    stale_page.context = MagicMock(browser=old_browser)
    stale_page.close = AsyncMock(side_effect=TimeoutError("stale close timeout"))

    await mgr.release_page(stale_page)
    assert mgr._browser_disconnected is False
    assert mgr.is_ready is True

    active_page = MagicMock()
    active_page.context = MagicMock(browser=new_browser)
    active_page.close = AsyncMock(side_effect=TimeoutError("current close timeout"))
    mgr._active_pages = 1
    await mgr.release_page(active_page)
    assert mgr._browser_disconnected is True
    assert mgr.is_ready is False


@pytest.mark.asyncio
async def test_renderer_route_callback_captures_degraded_flag_across_empty_context(
    tmp_path: Path,
) -> None:
    """Playwright 在独立空 Context 中回调 handle_route 时准确更新局部 box 且不污染共享属性。"""
    tpl_file = tmp_path / "t.html"
    tpl_file.write_text("<html><body>ok</body></html>", encoding="utf-8")
    tpl_cfg = TemplatesConfig(
        items=[TemplateItemConfig(name="t", path=str(tpl_file), viewport=ViewportConfig())]
    )
    renderer = ImageRenderer(
        templates_config=tpl_cfg,
        images_dir=str(tmp_path / "img"),
        render_config=TemplateRenderConfig(
            local_fonts_dir=str(tmp_path / "no_fonts"),
            remote_resource_cache_enabled=True,
        ),
        logger=logging.getLogger("test.renderer.ctx"),
    )

    registered: dict[str, object] = {}
    page = MagicMock()

    async def fake_route(pattern: str, handler: object) -> None:
        registered["handler"] = handler

    page.route = fake_route
    degraded_box = [False]
    token = _active_render_degraded.set(degraded_box)
    try:
        await renderer._install_resource_cache_routes(page)
    finally:
        _active_render_degraded.reset(token)

    route = MagicMock()
    route.request = MagicMock(
        url="https://fonts.googleapis.cn/css2?family=Test",
        resource_type="stylesheet",
        headers={},
    )
    route.fulfill = AsyncMock()
    renderer._get_remote_resource = AsyncMock(return_value=None)  # type: ignore[method-assign]

    empty_ctx = contextvars.Context()
    handler_fn = registered["handler"]
    assert callable(handler_fn)
    await empty_ctx.run(handler_fn, route)
    assert degraded_box[0] is True
    assert renderer._render_degraded is False


@pytest.mark.parametrize(
    ("raw_collins", "expected_computed"),
    [
        (True, None),
        (False, None),
        (float("inf"), None),
        (0, None),
        (-2, None),
        ("bad", None),
        ("4", 4),
        (6, 5),
    ],
)
def test_collins_sanitized_in_compute_and_both_templates(
    raw_collins: object,
    expected_computed: int | None,
    tmp_path: Path,
) -> None:
    """DataComputer 与双模板均安全拒绝布尔值、无穷大与非法字符串，且不输出空标签容器。"""
    now = datetime(2026, 2, 2, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    computer = DataComputer()
    computed = computer.compute(
        {
            "daily_english": {
                "word": "resilient",
                "phonetic": "/rɪˈzɪliənt/",
                "translation": "有韧性的",
                "collins": raw_collins,
                "oxford": False,
                "tag": [],
            }
        },
        now=now,
    )
    assert computed["daily_english"]["collins"] == expected_computed

    renderer = ImageRenderer(
        templates_config=TemplatesConfig(),
        images_dir=str(tmp_path / "img"),
        render_config=TemplateRenderConfig(),
        logger=logging.getLogger("test.collins"),
    )
    # 即使绕过 DataComputer 直接向模板传入脏值也绝不抛错或渲染空容器
    dirty_ctx = dict(computed)
    dirty_ctx["show_daily_english"] = True
    dirty_ctx["daily_english"] = {
        "word": "resilient",
        "phonetic": "/rɪˈzɪliənt/",
        "translation": "有韧性的",
        "collins": raw_collins,
        "oxford": False,
        "tag": [],
    }
    for tpl_name in ("moyuren.html", "moyuren_cute.html"):
        env = renderer._get_jinja_env(str(REPO_ROOT / "templates" / tpl_name))
        html = env.get_template(tpl_name).render(dirty_ctx)
        if expected_computed is None:
            assert '<div class="english-tags">' not in html
            assert '<div class="english-badges">' not in html


def test_template_stale_footer_handles_missing_updated_and_hidden_news(
    tmp_path: Path,
) -> None:
    """moyuren.html 无更新时间时不产生悬空分隔点，moyuren_cute.html 隐藏新闻时不误报仅新闻过期。"""
    now = datetime(2026, 2, 2, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    base = DataComputer().compute({}, now=now)
    renderer = ImageRenderer(
        templates_config=TemplatesConfig(),
        images_dir=str(tmp_path / "img"),
        render_config=TemplateRenderConfig(),
        logger=logging.getLogger("test.stale_footer"),
    )

    # 1) moyuren.html: news_meta.updated 为空但数据过期 -> 不出现悬空 "· 部分数据为缓存"
    env_m = renderer._get_jinja_env(str(REPO_ROOT / "templates" / "moyuren.html"))
    m_html = env_m.get_template("moyuren.html").render(
        {
            **base,
            "news_meta": {},
            "show_news": True,
            "data_freshness": {
                "is_stale": True,
                "news_is_stale": False,
                "source_date": None,
                "stale_sources": ["stock"],
            },
        }
    )
    assert "部分数据为缓存" in m_html
    assert "· 部分数据为缓存" not in m_html

    # 2) moyuren.html: show_news=False 且非新闻源过期 -> 页脚仍展示缓存提示
    m_no_news_html = env_m.get_template("moyuren.html").render(
        {
            **base,
            "show_news": False,
            "data_freshness": {
                "is_stale": True,
                "news_is_stale": False,
                "source_date": None,
                "stale_sources": ["stock"],
            },
        }
    )
    assert "部分数据为缓存" in m_no_news_html

    # 3) moyuren_cute.html: show_news=False 且仅新闻源过期 -> 不误报过期提示；股票过期 -> 正常提示
    env_c = renderer._get_jinja_env(str(REPO_ROOT / "templates" / "moyuren_cute.html"))
    c_only_news_stale = env_c.get_template("moyuren_cute.html").render(
        {
            **base,
            "show_news": False,
            "data_freshness": {
                "is_stale": True,
                "news_is_stale": True,
                "source_date": "2026-02-01",
                "stale_sources": ["news"],
            },
        }
    )
    assert "非当日" not in c_only_news_stale
    assert "部分数据为缓存" not in c_only_news_stale

    c_stock_stale = env_c.get_template("moyuren_cute.html").render(
        {
            **base,
            "show_news": False,
            "data_freshness": {
                "is_stale": True,
                "news_is_stale": True,
                "source_date": "2026-02-01",
                "stale_sources": ["news", "stock"],
            },
        }
    )
    assert "部分数据为缓存" in c_stock_stale


def test_all_example_detail_json_files_match_response_schema() -> None:
    """确保 example/detail_*.json 示例响应与 MoyurenDetailResponse 契约及时间格式完全一致。"""
    example_files = sorted((REPO_ROOT / "example").glob("detail_*.json"))
    assert len(example_files) >= 5
    for path in example_files:
        raw = json.loads(path.read_text(encoding="utf-8"))
        parsed = MoyurenDetailResponse.model_validate(raw)
        if parsed.stock_indices and parsed.stock_indices.updated:
            assert "/" in parsed.stock_indices.updated
        if parsed.is_stale is False and parsed.stock_indices is not None:
            assert parsed.stock_indices.is_stale is False
