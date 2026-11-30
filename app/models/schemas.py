"""API 请求/响应与每日持久化数据的 Pydantic 模型定义。"""

import json
import os
import tempfile
from datetime import date as calendar_date
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, field_validator

from app.core.errors import ErrorCode, StorageError
from app.core.fileutil import set_output_permissions

DAILY_DATA_SCHEMA_VERSION = 1


class TemplatePreviewRequest(BaseModel):
    """模板预览请求体（仅读取本地缓存或内置样例，无线上副作用）。"""

    template: str = Field(..., description="已发现的模板名称（如 moyuren）")
    date: str | None = Field(None, description="预览目标日期（YYYY-MM-DD），省略时取业务时区今天")
    data: Literal["cached", "sample"] = Field(
        "cached", description="数据来源：cached（优先读本地磁盘日缓存）或 sample（纯内置确定性样例）"
    )

    @field_validator("date")
    @classmethod
    def validate_preview_date(cls, value: str | None) -> str | None:
        """提供日期时，要求严格使用 ISO 日期格式。"""
        if value is not None and calendar_date.fromisoformat(value).isoformat() != value:
            raise ValueError("date must use YYYY-MM-DD format")
        return value


class TemplateListItemResponse(BaseModel):
    """单个可用模板的公开信息。"""

    name: str = Field(..., description="模板名称")
    description: str | None = Field(None, description="模板 HTML meta 中声明的描述")
    image: str | None = Field(None, description="当日已生成的该模板原图完整 URL，未生成时为 null")
    show_daily_english: bool = Field(True, description="模板是否展示每日英语模块")
    show_news: bool = Field(True, description="模板是否展示每日新闻模块")


def _validate_image_filename(filename: str) -> str:
    """校验图片文件名非空且不含路径分隔符、.. 或空字节。"""
    if not filename.strip() or any(part in filename for part in ("/", "\\", "..", "\x00")):
        raise ValueError("images must contain non-empty filenames without path separators or '..'")
    return filename


class ImageVariant(BaseModel):
    """持久化在每日 JSON 中的图片变体文件记录。"""

    filename: str
    format: Literal["jpeg", "webp"]
    width: int = Field(gt=0, strict=True)

    @field_validator("filename")
    @classmethod
    def validate_filename(cls, value: str) -> str:
        """使用与原图映射相同的文件名约束。"""
        return _validate_image_filename(value)


class ImageVariantResponse(BaseModel):
    """API 返回的单个图片变体信息。"""

    image: str = Field(..., description="该规格变体图片的完整访问 URL")
    format: Literal["jpeg", "webp"] = Field(..., description="图片编码格式")
    width: int = Field(..., description="图片实际像素宽度")


class MoyurenImageResponse(BaseModel):
    """摸鱼图片元数据 API 的响应模型。"""

    date: str = Field(..., description="图片日期，格式为 YYYY-MM-DD")
    updated: str = Field(..., description="生成时间（例如 2025/01/13 07:22:32）")
    updated_at: int = Field(..., description="生成时间的毫秒时间戳（13 位）")
    image: str = Field(..., description="图片文件的完整 URL")
    variants: list[ImageVariantResponse] = Field(
        default_factory=list, description="可用的多格式/多尺寸图片变体列表"
    )


class FunContentSchema(BaseModel):
    """趣味内容模型。"""

    type: str = Field(..., description="内容类型（joke、quote 等）")
    title: str = Field(..., description="含 emoji 的内容标题")
    text: str = Field(..., description="内容正文")


class DailyDataFile(BaseModel):
    """每日落盘 JSON（cache/data/YYYY-MM-DD.json）结构模型，兼容读取旧版文件字段。"""

    model_config = ConfigDict(extra="allow")

    schema_version: int = DAILY_DATA_SCHEMA_VERSION
    date: str
    updated: str
    updated_at: int = Field(ge=0, strict=True)
    images: dict[str, str]
    image_variants: dict[str, list[ImageVariant]] | None = None
    # 可选数据保留原始 JSON：历史文件可能使用旧格式。
    weekday: JsonValue = None
    lunar_date: JsonValue = None
    is_crazy_thursday: JsonValue = None
    date_info: JsonValue = None
    weekend: JsonValue = None
    payday: JsonValue = None
    solar_term: JsonValue = None
    guide: JsonValue = None
    holidays: JsonValue = None
    news_list: JsonValue = None
    news_meta: JsonValue = None
    fun_content: JsonValue = None
    kfc_content: JsonValue = None
    kfc_content_full: JsonValue = None
    stock_indices: JsonValue = None
    gold_price: JsonValue = None
    daily_english: JsonValue = None
    is_stale: bool | None = None
    source_date: str | None = None
    stale_sources: list[str] | None = None

    @field_validator("date")
    @classmethod
    def validate_date(cls, value: str) -> str:
        """要求日期使用规范的 YYYY-MM-DD 格式。"""
        if calendar_date.fromisoformat(value).isoformat() != value:
            raise ValueError("date must use YYYY-MM-DD format")
        return value

    @field_validator("images")
    @classmethod
    def validate_images(cls, value: dict[str, str]) -> dict[str, str]:
        """要求图片文件名不越出图片目录。"""
        for filename in value.values():
            _validate_image_filename(filename)
        return value

    @classmethod
    def load(cls, path: Path) -> Self:
        """读取并校验每日数据 JSON 文件，读取或结构校验失败时抛出 StorageError。"""
        try:
            return cls.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValidationError) as exc:
            raise StorageError(
                message=f"Failed to read data file {path}: {exc}",
                code=ErrorCode.STORAGE_READ_FAILED,
            ) from exc

    def dump_json(self) -> str:
        """序列化已设置字段和额外字段，始终包含结构版本号。"""
        data = self.model_dump(mode="json", exclude_unset=True)
        data["schema_version"] = self.schema_version
        return json.dumps(data, ensure_ascii=False, indent=2)

    def save_atomic(self, path: Path) -> None:
        """经同目录临时文件 + fsync + os.replace 原子写入每日数据 JSON。"""
        tmp_path: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent,
                prefix=".data_", suffix=".tmp", delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(self.dump_json())
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            set_output_permissions(tmp_path)
            os.replace(tmp_path, path)
        except Exception as exc:
            raise StorageError(message=f"Failed to update data file {path}: {exc}") from exc
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)


class DateInfoSchema(BaseModel):
    """包含完整日历详情的日期信息模型。"""

    year_month: str = Field(..., description="年月（例如 2026.02）")
    day: str = Field(..., description="当月第几日")
    week_cn: str = Field(..., description="中文星期（例如 星期一）")
    week_en: str = Field(..., description="英文星期（例如 Mon）")
    lunar_year: str = Field(..., description="农历年份（例如 乙巳年）")
    lunar_date: str = Field(..., description="农历日期（例如 正月初五）")
    zodiac: str = Field(..., description="生肖（例如 蛇）")
    constellation: str = Field(..., description="星座（例如 水瓶座）")
    moon_phase: str = Field(..., description="月相（例如 新月）")
    festival_solar: str | None = Field(None, description="公历节日名称")
    festival_lunar: str | None = Field(None, description="农历节日名称")
    legal_holiday: str | None = Field(None, description="法定节假日名称")
    is_holiday: bool = Field(..., description="今天是否为节假日")


class WeekendSchema(BaseModel):
    """周末倒计时信息。"""

    days_left: int = Field(..., description="距周末的天数（周末为 0）")
    is_weekend: bool = Field(..., description="今天是否为周末")


class PaydaySchema(BaseModel):
    """发薪日倒计时信息。"""

    date: str = Field(..., description="下一个发薪日日期，格式为 YYYY-MM-DD")
    days_left: int = Field(..., ge=0, description="距发薪日的天数（发薪日当天为 0）")
    is_today: bool = Field(..., description="今天是否为发薪日")
    day_of_month: int = Field(..., ge=1, le=31, description="配置的每月发薪日（1-31）")


class SolarTermSchema(BaseModel):
    """节气信息。"""

    name: str = Field(..., description="节气中文名（例如 立春）")
    name_en: str = Field(..., description="节气英文名（例如 Beginning of Spring）")
    days_left: int = Field(..., description="距该节气的天数")
    date: str = Field(..., description="节气日期，格式为 YYYY-MM-DD")
    is_today: bool = Field(..., description="今天是否为该节气")


class GuideSchema(BaseModel):
    """每日活动宜忌模型。"""

    yi: list[str] = Field(..., description="适宜的活动（宜）")
    ji: list[str] = Field(..., description="忌讳的活动（忌）")


class NewsMetaSchema(BaseModel):
    """新闻来源元数据。"""

    date: str | None = Field(None, description="新闻日期")
    updated: str | None = Field(None, description="新闻更新时间（例如 2025/01/13 07:22:32）")
    updated_at: int | None = Field(None, description="新闻更新的毫秒时间戳")


class HolidayDetailSchema(BaseModel):
    """节假日详细信息。"""

    name: str = Field(..., description="节假日名称")
    start_date: str = Field(..., description="开始日期，格式为 YYYY-MM-DD")
    end_date: str = Field(..., description="结束日期，格式为 YYYY-MM-DD")
    duration: int = Field(..., description="持续天数")
    days_left: int = Field(..., description="距节假日开始的天数")
    is_legal_holiday: bool = Field(..., description="是否为法定节假日")
    is_off_day: bool = Field(..., description="是否为休息日")


class KfcContentSchema(BaseModel):
    """KFC 疯狂星期四内容。"""

    title: str = Field(..., description="标题（CRAZY THURSDAY）")
    sub_title: str = Field(..., description="副标题（V我50）")
    content: str = Field(..., description="KFC 宣传文案")


class StockIndexItemSchema(BaseModel):
    """单个股票指数模型。"""

    code: str = Field(..., description="指数代码（例如 000001）")
    name: str = Field(..., description="指数名称（例如 上证指数）")
    price: float | None = Field(None, description="当前指数点位")
    change: float | None = Field(None, description="涨跌额")
    change_pct: float | None = Field(None, description="涨跌幅百分比")
    trend: str = Field(..., description="涨跌方向（up/down/flat）")
    market: str = Field(..., description="市场代码（A/HK/US）")
    is_trading_day: bool = Field(..., description="今天是否为该市场的交易日")


class StockIndicesSchema(BaseModel):
    """股票指数数据模型。"""

    items: list[StockIndexItemSchema] = Field(default_factory=list, description="股票指数列表")
    updated: str = Field(..., description="最近更新时间（例如 2025/01/13 07:22:32）")
    updated_at: int = Field(..., description="更新的毫秒时间戳")
    trading_day: dict[str, bool] = Field(..., description="各市场的交易日状态")
    is_stale: bool = Field(..., description="数据是否已过期（TTL 内的缓存不视为过期）")
    is_data_missing: bool = Field(
        False, description="所有行情获取均失败时，返回的占位数据中此值为 True"
    )


class GoldPriceSchema(BaseModel):
    """金价数据模型（保留上游 API 的原始值及可选日涨跌参考字段）。"""

    today_price: str | float | None = Field(None, description="今日金价")
    sell_price: str | float | None = Field(None, description="黄金回收价")
    unit: str = Field("元/克", description="价格单位")
    change_pct: float | None = Field(None, description="今日金价涨跌幅百分比")
    yesterday_price: str | float | None = Field(None, description="昨日金价/前收盘价")


class DailyEnglishSchema(BaseModel):
    """每日英语单词数据模型。"""

    word: str = Field(..., description="英文单词")
    phonetic: str | None = Field(None, description="音标")
    translation: str = Field("", description="中文释义")
    definition: str | None = Field(None, description="英文释义")
    collins: int | None = Field(None, description="柯林斯星级（1-5）")
    oxford: bool = Field(False, description="是否属于牛津核心 3000 词")
    tag: list[str] = Field(default_factory=list, description="考试标签列表")


class MoyurenDetailResponse(BaseModel):
    """摸鱼详情 API 的响应模型。"""

    date: str = Field(..., description="图片日期，格式为 YYYY-MM-DD")
    updated: str = Field(..., description="生成时间（例如 2025/01/13 07:22:32）")
    updated_at: int = Field(..., description="生成时间的毫秒时间戳（13 位）")
    image: str = Field(..., description="图片文件的完整 URL")
    variants: list[ImageVariantResponse] = Field(
        default_factory=list, description="可用的多格式/多尺寸图片变体列表"
    )
    weekday: str = Field(..., description="中文星期（例如 星期日）")
    lunar_date: str = Field(..., description="农历日期")
    fun_content: FunContentSchema | None = Field(None, description="趣味内容（笑话、一言等）")
    is_crazy_thursday: bool = Field(..., description="是否为星期四")
    kfc_content: str | None = Field(None, description="KFC 疯狂星期四内容（仅星期四提供）")
    # 完整渲染数据字段
    date_info: DateInfoSchema | None = Field(None, description="完整日期信息")
    weekend: WeekendSchema | None = Field(None, description="周末倒计时信息")
    payday: PaydaySchema | None = Field(None, description="发薪日倒计时信息（未启用时为 null）")
    solar_term: SolarTermSchema | None = Field(None, description="节气信息")
    guide: GuideSchema | None = Field(None, description="每日宜忌指南")
    news_list: list[str] | None = Field(None, description="新闻文本列表")
    news_meta: NewsMetaSchema | None = Field(None, description="新闻来源元数据")
    holidays: list[HolidayDetailSchema] | None = Field(None, description="节假日详情列表")
    kfc_content_full: KfcContentSchema | None = Field(None, description="完整 KFC 内容对象")
    stock_indices: StockIndicesSchema | None = Field(None, description="股票市场指数数据")
    gold_price: GoldPriceSchema | None = Field(None, description="金价数据")
    daily_english: DailyEnglishSchema | None = Field(None, description="每日英语单词数据")
    is_stale: bool = Field(False, description="渲染数据是否过期")
    source_date: str | None = Field(None, description="来源数据日期，格式为 YYYY-MM-DD")


class ErrorDetail(BaseModel):
    """错误详情模型。"""

    code: str
    message: str


class ErrorResponse(BaseModel):
    """标准错误响应模型。"""

    error: ErrorDetail
