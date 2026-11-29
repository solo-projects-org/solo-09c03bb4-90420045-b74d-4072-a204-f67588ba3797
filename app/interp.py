"""30 天模式月 → 公历月的累计雨量线性插值与整毫米量化。

模式月固定 30 天；公历月有 D 天（28/29/30/31）。公历第 d 个日界
（d=0 为月初，d=D 为月末）在月内的位置为 d/D，对应模式时刻 t = 30·d/D。
累计雨量曲线在模式日界之间按折线插值；输出日量取插值累计的四舍五入之差，
从而保证：

* 任一公历日界，输出日量的累计值与插值相差不超过 0.5 毫米；
* 月末总量与原档（30 天模式量之和，整数）严格相等；
* 输出日量非负（累计曲线单调不减，四舍五入保持单调）。

全程使用 Fraction 精确有理数运算，无浮点误差。
"""
from __future__ import annotations

import calendar
from fractions import Fraction
from typing import Sequence

MODEL_DAYS = 30  # 模式月固定天数


def days_in_month(year: int, month: int) -> int:
    """公历 year 年 month 月的天数 D。"""
    return calendar.monthrange(year, month)[1]


def cumulative_at(model_daily: Sequence[int], boundary: int, dim: int) -> Fraction:
    """累计雨量曲线在公历日界 boundary（0..dim）处的精确插值（毫米）。

    model_daily: 30 个非负整数，模式日 1..30 的日量。
    """
    if len(model_daily) != MODEL_DAYS:
        raise ValueError(f"模式月必须有 {MODEL_DAYS} 天，实得 {len(model_daily)}")
    if not 0 <= boundary <= dim:
        raise ValueError(f"日界 {boundary} 超出 0..{dim}")
    cum = [0] * (MODEL_DAYS + 1)
    for i, v in enumerate(model_daily, start=1):
        cum[i] = cum[i - 1] + v
    t = Fraction(MODEL_DAYS * boundary, dim)  # 日界对应的模式时刻
    k = min(int(t), MODEL_DAYS - 1)  # t=30 时落在最后一段的右端点
    frac = t - k
    return Fraction(cum[k]) + frac * model_daily[k]


def _round_half_up(x: Fraction) -> int:
    """非负分数四舍五入（0.5 向上）到最近整数，误差至多半毫米。"""
    return (2 * x.numerator + x.denominator) // (2 * x.denominator)


def gregorian_daily_amounts(model_daily: Sequence[int], dim: int) -> list[int]:
    """把 30 天模式日量映射为 dim 天的公历整毫米日量。

    日量 = 相邻日界插值累计的四舍五入之差；累计舍入值与插值相差 ≤0.5mm，
    月末舍入值等于模式月总量（整数，无舍入误差）。
    """
    if len(model_daily) != MODEL_DAYS:
        raise ValueError(f"模式月必须有 {MODEL_DAYS} 天，实得 {len(model_daily)}")
    if any(v < 0 for v in model_daily):
        raise ValueError("模式日量不得为负")
    out: list[int] = []
    prev = 0
    for d in range(1, dim + 1):
        q = _round_half_up(cumulative_at(model_daily, d, dim))
        out.append(q - prev)
        prev = q
    return out
