"""挂在 app.state.services 上的类型化服务依赖容器。"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.cache import CacheCleaner
    from app.services.compute import DataComputer
    from app.services.daily_english import CachedDailyEnglishService
    from app.services.fetcher import CachedDataFetcher
    from app.services.fun_content import CachedFunContentService
    from app.services.generator import ImageGenerator
    from app.services.gold_price import CachedGoldPriceService
    from app.services.holiday import CachedHolidayService
    from app.services.kfc import CachedKfcService
    from app.services.renderer import ImageRenderer
    from app.services.stock_index import StockIndexService
    from app.services.notifier import WebhookNotifier


@dataclass
class AppServices:
    """应用运行期服务集合；可选数据源或通知未启用时对应字段为 None。"""

    data_fetcher: "CachedDataFetcher | None"
    holiday_service: "CachedHolidayService | None"
    fun_content_service: "CachedFunContentService | None"
    kfc_service: "CachedKfcService | None"
    stock_index_service: "StockIndexService | None"
    gold_price_service: "CachedGoldPriceService | None"
    daily_english_service: "CachedDailyEnglishService | None"
    image_renderer: "ImageRenderer"
    data_computer: "DataComputer"
    cache_cleaner: "CacheCleaner"
    generator: "ImageGenerator"
    notifier: "WebhookNotifier | None" = None
