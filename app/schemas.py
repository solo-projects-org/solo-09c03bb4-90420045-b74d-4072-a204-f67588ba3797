"""请求/响应模型。"""
from __future__ import annotations

from datetime import date

from pydantic import BaseModel, Field


class DayRecord(BaseModel):
    day: int = Field(ge=1, le=30, description="模式日号 1-30")
    rain_mm: int = Field(ge=0, description="非负整数毫米雨量")


class BatchIn(BaseModel):
    revision: int = Field(ge=1, description="修订号（正整数）")
    records: list[DayRecord] = Field(min_length=1, description="本批记录")


class BatchResult(BaseModel):
    year: int
    month: int
    revision: int
    inserted: int = Field(description="本批新入库天数")
    already_present: int = Field(description="批内与存档一致、幂等跳过的天数")
    days_reported: int = Field(description="该修订当前已报天数")
    complete: bool = Field(description="该修订是否已补齐 30 天")
    missing_days: list[int] = Field(description="该修订尚缺的模式日号")


class DayOut(BaseModel):
    date: date
    rain_mm: int | None = Field(description="整毫米日量；缺报月份为 null")


class MonthOut(BaseModel):
    year: int
    month: int
    status: str = Field(description="ok=正常供数；missing=缺报；incomplete=指定修订未补齐")
    revision: int | None = Field(description="实际所用修订号（缺报为 null）")
    days_reported: int
    month_total_mm: int | None = Field(description="公历月总量（等于原档 30 天之和）")
    detail: str | None = None


class DailyRangeOut(BaseModel):
    start: date
    end: date
    revision: int | None = Field(description="请求指定的修订号；null 表示默认取各月最高完整修订")
    days: list[DayOut]
    months: list[MonthOut]


class RevisionInfo(BaseModel):
    revision: int
    days_reported: int = Field(description="已报天数（报过 0 的日也计入）")
    complete: bool
    missing_days: list[int] = Field(description="该修订尚未报过的模式日号")
    created_at: str
    updated_at: str


class MonthInfoOut(BaseModel):
    year: int
    month: int
    revisions: list[RevisionInfo]


class CompactionStatus(BaseModel):
    revisions_total: int
    legacy_revisions_pending: int = Field(description="尚未整理的旧修订数")
    zero_detail_rows_remaining: int = Field(description="仍占明细行的 0 值天数（整理后应为 0）")
    batch_limit: int = Field(description="单次整理的旧修订处理上限")


class CompactionResult(BaseModel):
    processed: int = Field(description="本轮整理的旧修订数")
    remaining: int = Field(description="整理后仍未处理的旧修订数")
    limit: int
