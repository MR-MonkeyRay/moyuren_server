"""测试 app/services/gold_price.py 与金价计算。"""

import json
import logging
from pathlib import Path

import httpx
import pytest
import respx
from httpx import Response

from app.core.config import GoldPriceSource, InstancesConfig
from app.services.compute import DomainDataAggregator
from app.services.gold_price import CachedGoldPriceService, GoldPriceService


class TestGoldPriceServiceParseResponse:
    """测试 GoldPriceService._parse_response。"""

    def _make_service(self) -> GoldPriceService:
        config = GoldPriceSource(url="https://example.com/gold", timeout_sec=5)
        return GoldPriceService(config=config, logger=logging.getLogger("test"))

    def test_parse_valid_response(self) -> None:
        """测试解析有效的金价响应。"""
        service = self._make_service()
        data = {
            "data": {
                "metals": [
                    {
                        "name": "今日金价",
                        "today_price": "680.00",
                        "sell_price": "670.00",
                        "unit": "元/克",
                    },
                    {"name": "其他", "today_price": "100.00"},
                ]
            }
        }
        result = service._parse_response(data)
        assert result == {
            "today_price": "680.00",
            "sell_price": "670.00",
            "unit": "元/克",
        }

    @pytest.mark.parametrize(
        ("today_price", "sell_price"),
        [
            (None, "670.00"),
            ("680.00", None),
            ("", "670.00"),
            ("--", "670.00"),
            ("NaN", "670.00"),
            ("Infinity", "670.00"),
            ("-Infinity", "670.00"),
            (0, "670.00"),
            ("680.00", 0),
            (-680.0, "670.00"),
            ("680.00", -1.0),
            (True, "670.00"),
            ("680.00", False),
        ],
    )
    def test_parse_rejects_non_positive_or_non_finite_prices(
        self, today_price: object, sell_price: object
    ) -> None:
        """上游返回空值、占位符、NaN/Inf、布尔值或非正数时返回 None，拒绝污染缓存。"""
        service = self._make_service()
        data = {
            "data": {
                "metals": [
                    {
                        "name": "今日金价",
                        "today_price": today_price,
                        "sell_price": sell_price,
                        "unit": "元/克",
                    }
                ]
            }
        }
        assert service._parse_response(data) is None

    @pytest.mark.parametrize(
        ("overrides", "accepted"),
        [
            # 主源 2026-12-18 的真实响应
            ({}, True),
            # 今日价略低于尚未刷新的最低价，属正常误差
            ({"today_price": "790.5"}, True),
            # 缺少高低价时仅校验买卖价偏差
            ({"high_price": None, "low_price": None}, True),
            # 公共实例 2026-12-18 返回的错乱数据
            ({"today_price": "191.8", "sell_price": "279.9", "high_price": "193.3", "low_price": "195.6"}, False),
            ({"today_price": "191.8", "sell_price": "279.9", "high_price": None, "low_price": None}, False),
            ({"high_price": "791.8", "low_price": "801.68"}, False),
            ({"high_price": "700", "low_price": "690"}, False),
            ({"high_price": "900", "low_price": "880"}, False),
        ],
    )
    def test_parse_rejects_inconsistent_quotes(
        self, overrides: dict[str, str | None], accepted: bool
    ) -> None:
        """买卖价偏差过大、高低价倒挂或今日价明显越出当日区间时拒绝该响应。"""
        metal: dict[str, str | None] = {
            "name": "今日金价",
            "today_price": "792.36",
            "sell_price": "789.36",
            "high_price": "801.68",
            "low_price": "791.8",
            "unit": "元/克",
            **overrides,
        }
        result = self._make_service()._parse_response({"data": {"metals": [metal]}})
        assert (result is not None) is accepted

    def test_parse_preserves_optional_change_fields(self) -> None:
        """上游若同时提供真实日涨跌幅或昨收价时一并解析保留。"""
        service = self._make_service()
        data = {
            "data": {
                "metals": [
                    {
                        "name": "今日金价",
                        "today_price": "660.00",
                        "sell_price": "650.00",
                        "yesterday_price": "675.00",
                        "change_percent": "-2.22%",
                        "unit": None,
                    }
                ]
            }
        }
        result = service._parse_response(data)
        assert result == {
            "today_price": "660.00",
            "sell_price": "650.00",
            "unit": "元/克",
            "change_pct": -2.22,
            "yesterday_price": 675.0,
        }

    def test_parse_non_dict_response(self) -> None:
        """测试非字典响应返回 None。"""
        service = self._make_service()
        assert service._parse_response("not a dict") is None
        assert service._parse_response([1, 2, 3]) is None
        assert service._parse_response(None) is None

    def test_parse_missing_metals(self) -> None:
        """测试 metals 字段缺失或无效的响应。"""
        service = self._make_service()
        assert service._parse_response({"data": None}) is None
        assert service._parse_response({"data": {}}) is None
        assert service._parse_response({"data": {"metals": "not a list"}}) is None

    def test_parse_no_today_gold_price(self) -> None:
        """测试响应中没有“今日金价”条目的情况。"""
        service = self._make_service()
        data = {"data": {"metals": [{"name": "白银", "today_price": "5.00"}]}}
        assert service._parse_response(data) is None

    def test_parse_empty_metals_list(self) -> None:
        """测试 metals 列表为空的响应。"""
        service = self._make_service()
        data = {"data": {"metals": []}}
        assert service._parse_response(data) is None

    def test_parse_default_unit(self) -> None:
        """测试未提供单位时使用默认单位。"""
        service = self._make_service()
        data = {
            "data": {
                "metals": [
                    {"name": "今日金价", "today_price": "680.00", "sell_price": "670.00"}
                ]
            }
        }
        result = service._parse_response(data)
        assert result is not None
        assert result["unit"] == "元/克"


class TestComputeGoldPrice:
    """测试 DomainDataAggregator._compute_gold_price 金融语义与边界防御。"""

    def _make_aggregator(self) -> DomainDataAggregator:
        return DomainDataAggregator()

    def test_compute_retail_vs_recycle_keeps_neutral_trend(self) -> None:
        """仅有零售价与回收价时保持中性 trend='flat'，避免将买卖折价误标为金价上涨。"""
        agg = self._make_aggregator()
        raw_data = {
            "gold_price": {
                "today_price": "680.00",
                "sell_price": "670.00",
                "unit": "元/克",
            }
        }
        result = agg._compute_gold_price(raw_data)
        assert result is not None
        assert result["name"] == "今日金价"
        assert result["price"] == "680.00"
        assert result["recycle_price"] == "670.00"
        assert result["unit"] == "元/克"
        assert result["spread_pct"] == "+1.49%"
        assert result["change_pct"] is None
        assert result["trend"] == "flat"

    def test_compute_real_daily_change_up_down_flat(self) -> None:
        """提供真实昨收价或日涨跌幅时准确计算 up/down/flat 趋势。"""
        agg = self._make_aggregator()

        up_res = agg._compute_gold_price(
            {
                "gold_price": {
                    "today_price": "680.00",
                    "sell_price": "670.00",
                    "yesterday_price": "670.00",
                }
            }
        )
        assert up_res is not None
        assert up_res["trend"] == "up"
        assert up_res["change_pct"] == "+1.49%"

        down_res = agg._compute_gold_price(
            {
                "gold_price": {
                    "today_price": "660.00",
                    "sell_price": "650.00",
                    "change_pct": -1.5,
                }
            }
        )
        assert down_res is not None
        assert down_res["trend"] == "down"
        assert down_res["change_pct"] == "-1.50%"

        flat_res = agg._compute_gold_price(
            {
                "gold_price": {
                    "today_price": "670.00",
                    "sell_price": "660.00",
                    "yesterday_price": "670.00",
                }
            }
        )
        assert flat_res is not None
        assert flat_res["trend"] == "flat"
        assert flat_res["change_pct"] == "+0.00%"

    def test_compute_gold_price_missing_data(self) -> None:
        """测试金价数据缺失或无效的情况。"""
        agg = self._make_aggregator()
        assert agg._compute_gold_price({}) is None
        assert agg._compute_gold_price({"gold_price": None}) is None
        assert agg._compute_gold_price({"gold_price": "not a dict"}) is None

    @pytest.mark.parametrize(
        "bad_payload",
        [
            {"today_price": "abc", "sell_price": "670.00"},
            {"today_price": "NaN", "sell_price": "670.00"},
            {"today_price": "Infinity", "sell_price": "670.00"},
            {"today_price": "680.00", "sell_price": "NaN"},
            {"today_price": 0, "sell_price": "670.00"},
            {"today_price": -10, "sell_price": "670.00"},
            {"today_price": "680.00", "sell_price": -5},
            {"today_price": True, "sell_price": "670.00"},
            {"today_price": "680.00", "sell_price": False},
        ],
    )
    def test_compute_gold_price_invalid_values(
        self, bad_payload: dict[str, object]
    ) -> None:
        """测试金价包含非数值、NaN/Inf、布尔值或负数时安全返回 None。"""
        agg = self._make_aggregator()
        assert agg._compute_gold_price({"gold_price": bad_payload}) is None

    def test_compute_gold_price_missing_keys(self) -> None:
        """测试金价缺少必需字段的情况。"""
        agg = self._make_aggregator()
        raw_data = {"gold_price": {"today_price": "680.00"}}  # 缺少 sell_price
        assert agg._compute_gold_price(raw_data) is None

    def test_compute_gold_price_zero_sell_price(self) -> None:
        """测试历史缓存中卖出价为零时不抛除零异常且不伪造上涨趋势。"""
        agg = self._make_aggregator()
        raw_data = {"gold_price": {"today_price": "680.00", "sell_price": "0"}}
        result = agg._compute_gold_price(raw_data)
        assert result is not None
        assert result["spread_pct"] == "+0.00%"
        assert result["recycle_price"] is None
        assert result["trend"] == "flat"

    def test_compute_gold_price_default_unit(self) -> None:
        """测试未提供单位时使用默认单位。"""
        agg = self._make_aggregator()
        raw_data = {"gold_price": {"today_price": "680.00", "sell_price": "670.00"}}
        result = agg._compute_gold_price(raw_data)
        assert result is not None
        assert result["unit"] == "元/克"


class TestGoldPriceServiceFetch:
    """测试 GoldPriceService.fetch_gold_price 异步方法。"""

    def _make_config(self) -> GoldPriceSource:
        """创建 mock 配置。"""
        return GoldPriceSource(url="https://example.com/gold", timeout_sec=5)

    @respx.mock
    async def test_fetch_success_with_injected_client(self) -> None:
        """测试使用注入的 HTTP 客户端成功获取数据。"""
        config = self._make_config()
        respx.get(config.url).mock(
            return_value=Response(
                200,
                json={
                    "data": {
                        "metals": [
                            {
                                "name": "今日金价",
                                "today_price": "680.00",
                                "sell_price": "670.00",
                                "unit": "元/克",
                            }
                        ]
                    }
                },
            )
        )

        async with httpx.AsyncClient() as client:
            service = GoldPriceService(
                config, http_client=client, logger=logging.getLogger("test")
            )
            result = await service.fetch_gold_price()

        assert result is not None
        assert result["today_price"] == "680.00"
        assert result["sell_price"] == "670.00"
        assert result["unit"] == "元/克"

    @respx.mock
    async def test_fetch_success_without_injected_client(self) -> None:
        """测试未注入客户端时，创建临时客户端成功获取数据。"""
        config = self._make_config()
        respx.get(config.url).mock(
            return_value=Response(
                200,
                json={
                    "data": {
                        "metals": [
                            {
                                "name": "今日金价",
                                "today_price": "690.00",
                                "sell_price": "680.00",
                            }
                        ]
                    }
                },
            )
        )

        service = GoldPriceService(config, logger=logging.getLogger("test"))
        result = await service.fetch_gold_price()

        assert result is not None
        assert result["today_price"] == "690.00"
        assert result["sell_price"] == "680.00"
        assert result["unit"] == "元/克"

    @respx.mock
    async def test_fetch_timeout_returns_none(self) -> None:
        """测试发生 TimeoutException 时返回 None。"""
        config = self._make_config()
        respx.get(config.url).mock(side_effect=httpx.TimeoutException("timeout"))

        service = GoldPriceService(config, logger=logging.getLogger("test"))
        result = await service.fetch_gold_price()

        assert result is None

    @respx.mock
    async def test_fetch_http_status_error_returns_none(self) -> None:
        """测试发生 HTTPStatusError 时返回 None。"""
        config = self._make_config()
        respx.get(config.url).mock(return_value=Response(500))

        service = GoldPriceService(config, logger=logging.getLogger("test"))
        result = await service.fetch_gold_price()

        assert result is None

    @respx.mock
    async def test_fetch_generic_exception_returns_none(self) -> None:
        """测试发生一般异常时返回 None。"""
        config = self._make_config()
        respx.get(config.url).mock(side_effect=Exception("network error"))

        service = GoldPriceService(config, logger=logging.getLogger("test"))
        result = await service.fetch_gold_price()

        assert result is None

    @respx.mock
    async def test_fetch_with_injected_client_uses_same_client(self) -> None:
        """测试复用注入的客户端，而非创建新客户端。"""
        config = self._make_config()
        route = respx.get(config.url).mock(
            return_value=Response(
                200,
                json={
                    "data": {
                        "metals": [
                            {
                                "name": "今日金价",
                                "today_price": "700.00",
                                "sell_price": "690.00",
                            }
                        ]
                    }
                },
            )
        )

        async with httpx.AsyncClient() as client:
            service = GoldPriceService(
                config, http_client=client, logger=logging.getLogger("test")
            )
            await service.fetch_gold_price()
            await service.fetch_gold_price()

        assert route.call_count == 2

    @respx.mock
    async def test_fetch_switches_to_public_instance(self) -> None:
        """测试主源被阻止时回退到公共实例。"""
        config = GoldPriceSource(url="https://api.example.com/gold", timeout_sec=5)
        instances = InstancesConfig(urls=["https://inst.example.com"])
        respx.get("https://api.example.com/gold").mock(return_value=Response(403))
        respx.get("https://inst.example.com/gold").mock(
            return_value=Response(
                200,
                json={
                    "data": {
                        "metals": [
                            {
                                "name": "今日金价",
                                "today_price": "680.00",
                                "sell_price": "670.00",
                                "unit": "元/克",
                            }
                        ]
                    }
                },
            )
        )

        async with httpx.AsyncClient() as client:
            service = GoldPriceService(
                config,
                http_client=client,
                logger=logging.getLogger("test"),
                instances=instances,
            )
            result = await service.fetch_gold_price()

        assert result == {
            "today_price": "680.00",
            "sell_price": "670.00",
            "unit": "元/克",
        }

    @respx.mock
    async def test_invalid_numeric_primary_data_switches_to_public_instance(
        self,
    ) -> None:
        """主源返回占位符 '--' 或 null 价格时自动回退到健康公共实例，防止脏数据落盘。"""
        config = GoldPriceSource(url="https://api.example.com/gold", timeout_sec=5)
        instances = InstancesConfig(urls=["https://inst.example.com"])
        primary_route = respx.get("https://api.example.com/gold").mock(
            return_value=Response(
                200,
                json={
                    "data": {
                        "metals": [
                            {
                                "name": "今日金价",
                                "today_price": "--",
                                "sell_price": None,
                                "unit": "元/克",
                            }
                        ]
                    }
                },
            )
        )
        instance_route = respx.get("https://inst.example.com/gold").mock(
            return_value=Response(
                200,
                json={
                    "data": {
                        "metals": [
                            {
                                "name": "今日金价",
                                "today_price": "681.00",
                                "sell_price": "671.00",
                                "unit": "元/克",
                            }
                        ]
                    }
                },
            )
        )

        async with httpx.AsyncClient() as client:
            service = GoldPriceService(
                config,
                http_client=client,
                logger=logging.getLogger("test"),
                instances=instances,
            )
            result = await service.fetch_gold_price()

        assert result == {
            "today_price": "681.00",
            "sell_price": "671.00",
            "unit": "元/克",
        }
        assert primary_route.called
        assert instance_route.called

    @respx.mock
    async def test_fetch_returns_none_when_all_endpoints_unusable(self) -> None:
        """测试主源和公共实例均不可用时返回 None。"""
        config = GoldPriceSource(url="https://api.example.com/gold", timeout_sec=5)
        instances = InstancesConfig(urls=["https://inst.example.com"])
        respx.get("https://api.example.com/gold").mock(return_value=Response(403))
        respx.get("https://inst.example.com/gold").mock(
            return_value=Response(200, json={"data": {"metals": []}})
        )

        async with httpx.AsyncClient() as client:
            service = GoldPriceService(
                config,
                http_client=client,
                logger=logging.getLogger("test"),
                instances=instances,
            )
            result = await service.fetch_gold_price()

        assert result is None


class TestCachedGoldPriceService:
    """测试 CachedGoldPriceService。"""

    def _make_config(self) -> GoldPriceSource:
        """创建 mock 配置。"""
        return GoldPriceSource(url="https://example.com/gold", timeout_sec=5)

    @pytest.fixture
    def cache_dir(self, tmp_path: Path) -> Path:
        """创建临时缓存目录。"""
        cache_dir = tmp_path / "daily"
        cache_dir.mkdir()
        return cache_dir

    @respx.mock
    def test_init_creates_service(self, cache_dir: Path) -> None:
        """测试构造函数正确初始化内部服务。"""
        config = self._make_config()
        logger = logging.getLogger("test")

        service = CachedGoldPriceService(config, logger, cache_dir)

        assert service._service is not None
        assert isinstance(service._service, GoldPriceService)

    async def test_init_with_http_client(self, cache_dir: Path) -> None:
        """测试构造函数将 HTTP 客户端传递给内部服务。"""
        config = self._make_config()
        logger = logging.getLogger("test")

        async with httpx.AsyncClient() as client:
            service = CachedGoldPriceService(
                config, logger, cache_dir, http_client=client
            )
            assert service._service._http_client is client

    def test_poisoned_cache_entry_is_rejected(self, cache_dir: Path) -> None:
        """历史遗留的非数值或空值金价脏缓存应被拒绝加载。"""
        config = self._make_config()
        service = CachedGoldPriceService(config, logging.getLogger("test"), cache_dir)
        (cache_dir / "gold_price.json").write_text(
            json.dumps(
                {
                    "date": service.cache_key(),
                    "data": {"today_price": None, "sell_price": "--", "unit": "元/克"},
                    "fetched_at": 0,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        assert service.is_cache_valid() is False
        assert service.load_cache() is None

    def test_implausible_cache_entry_is_rejected(self, cache_dir: Path) -> None:
        """旧版本写入的错乱金价不再作为当日缓存或降级数据使用。"""
        service = CachedGoldPriceService(
            config=GoldPriceSource(url="https://example.com/gold", timeout_sec=5),
            logger=logging.getLogger("test"),
            cache_dir=cache_dir,
        )
        service.save_cache({"today_price": "191.8", "sell_price": "279.9", "unit": "元/克"})
        assert service.load_cache() is None
        assert service.is_cache_valid() is False

        service.save_cache({"today_price": "792.36", "sell_price": "789.36", "unit": "元/克"})
        assert service.is_cache_valid() is True

    @respx.mock
    async def test_fetch_fresh_delegates_to_service(self, cache_dir: Path) -> None:
        """测试 fetch_fresh 委托 GoldPriceService.fetch_gold_price 获取数据。"""
        config = self._make_config()
        respx.get(config.url).mock(
            return_value=Response(
                200,
                json={
                    "data": {
                        "metals": [
                            {
                                "name": "今日金价",
                                "today_price": "680.00",
                                "sell_price": "670.00",
                                "unit": "元/克",
                            }
                        ]
                    }
                },
            )
        )

        service = CachedGoldPriceService(config, logging.getLogger("test"), cache_dir)
        result = await service.fetch_fresh()

        assert result is not None
        assert result["today_price"] == "680.00"

    @respx.mock
    async def test_fetch_fresh_returns_none_on_error(self, cache_dir: Path) -> None:
        """测试底层服务失败时 fetch_fresh 返回 None。"""
        config = self._make_config()
        respx.get(config.url).mock(side_effect=httpx.TimeoutException("timeout"))

        service = CachedGoldPriceService(config, logging.getLogger("test"), cache_dir)
        result = await service.fetch_fresh()

        assert result is None
