"""FastAPI 路由：单点供数接口。"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import date, timedelta

from fastapi import FastAPI, HTTPException, Path, Query

from . import db, interp
from .schemas import (
    BatchIn,
    BatchResult,
    CompactionResult,
    CompactionStatus,
    DailyRangeOut,
    DayOut,
    MonthInfoOut,
    MonthOut,
)

MAX_RANGE_DAYS = int(os.environ.get("RAIN_MAX_RANGE_DAYS", "3662"))  # 约 10 年


@asynccontextmanager
async def lifespan(_: FastAPI):
    # 启动后自动整理旧库零值明细；每轮单独写事务、逐批推进，可随时重启续做
    db.start_background_compaction()
    try:
        yield
    finally:
        db.stop_background_compaction()


app = FastAPI(
    title="模式降水供数服务",
    version="1.1.0",
    lifespan=lifespan,
    description=(
        "接收固定 30 天模式月的整毫米日雨量（按年月与修订号存档，可分批补齐），"
        "按公历日界在月内的位置对累计雨量做线性插值，输出公历整毫米日量。"
        "报过的 0 值日只记在修订位图里，不占逐日明细行。"
    ),
)


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.post("/api/v1/months/{year}/{month}/batches", response_model=BatchResult)
def submit_batch(
    body: BatchIn,
    year: int = Path(ge=1, le=9999),
    month: int = Path(ge=1, le=12),
) -> dict:
    """提交一批模式日量记录。同版同日异值 → 409 整批退回，原供数照常。"""
    by_day: dict[int, int] = {}
    for rec in body.records:  # 批内同日异值同样整批退回
        prev = by_day.get(rec.day)
        if prev is not None and prev != rec.rain_mm:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "conflicting_values",
                    "message": (
                        f"批内模式日 {rec.day} 出现两个不同值 "
                        f"{prev} 与 {rec.rain_mm}，整批退回"
                    ),
                    "conflicts": [
                        {"day": rec.day, "stored_rain_mm": prev,
                         "submitted_rain_mm": rec.rain_mm}
                    ],
                },
            )
        by_day[rec.day] = rec.rain_mm
    try:
        return db.submit_batch(year, month, body.revision, sorted(by_day.items()))
    except db.ConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "conflicting_values",
                "message": "与已存档同版同日的值不一致，整批退回，原供数照常",
                "conflicts": exc.conflicts,
            },
        ) from exc


@app.get("/api/v1/maintenance/compaction", response_model=CompactionStatus)
def compaction_status() -> dict:
    """查看旧库整理进度与残留零值明细行数。"""
    return db.compaction_status()


@app.post("/api/v1/maintenance/compaction", response_model=CompactionResult)
def compaction_run(
    limit: int | None = Query(
        None, ge=1, description="本轮最多整理的旧修订数；缺省取 RAIN_COMPACT_BATCH_REVISIONS"),
) -> dict:
    """手动执行一轮增量整理（单事务内最多处理 limit 个旧修订）。"""
    return db.compact_legacy_revisions(limit)


@app.get("/api/v1/months/{year}/{month}", response_model=MonthInfoOut)
def month_info(
    year: int = Path(ge=1, le=9999),
    month: int = Path(ge=1, le=12),
) -> dict:
    """查看某月各修订的存档情况（已报天数、是否补齐）。"""
    return {"year": year, "month": month,
            "revisions": db.month_revisions(year, month)}


@app.get("/api/v1/daily", response_model=DailyRangeOut)
def daily_range(
    start: date = Query(..., description="起始公历日期 YYYY-MM-DD"),
    end: date = Query(..., description="结束公历日期 YYYY-MM-DD（含）"),
    revision: int | None = Query(
        None, ge=1, description="指定修订号复取；缺省取各月最高的完整修订"),
) -> DailyRangeOut:
    """按日期范围取公历日量与所用修订；缺报月份标明，日量为 null。"""
    if end < start:
        raise HTTPException(status_code=422, detail="end 不能早于 start")
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        raise HTTPException(
            status_code=422, detail=f"范围超过 {MAX_RANGE_DAYS} 天上限")

    months = db.fetch_range(start, end, revision)  # 单事务，同一已提交状态
    days_out: list[DayOut] = []
    months_out: list[MonthOut] = []
    for m in months:
        y, mo = m["year"], m["month"]
        dim = interp.days_in_month(y, mo)
        if m["status"] == "ok":
            # 日量只依赖该月存档，与查询范围无关 → 短范围与整月切片一致
            daily: list[int | None] = interp.gregorian_daily_amounts(
                m["model_daily"], dim)
            total: int | None = sum(m["model_daily"])
        else:
            daily = [None] * dim
            total = None
        first = date(y, mo, 1)
        for i in range(dim):
            d = first + timedelta(days=i)
            if start <= d <= end:
                days_out.append(DayOut(date=d, rain_mm=daily[i]))
        months_out.append(MonthOut(
            year=y, month=mo, status=m["status"], revision=m["revision"],
            days_reported=m["days_reported"], month_total_mm=total,
            detail=m.get("detail")))
    days_out.sort(key=lambda x: x.date)
    return DailyRangeOut(start=start, end=end, revision=revision,
                         days=days_out, months=months_out)
