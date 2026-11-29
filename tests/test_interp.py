"""插值与量化的性质测试：半毫米误差界、月末总量守恒、非负性。"""
from __future__ import annotations

import random
from fractions import Fraction

import pytest

from app import interp

YEAR_MONTHS = [  # 覆盖 28/29/30/31 天的公历月
    (2023, 1), (2023, 2), (2024, 2), (2023, 3), (2023, 4), (2023, 12),
]


def check_properties(model: list[int], year: int, month: int) -> None:
    dim = interp.days_in_month(year, month)
    out = interp.gregorian_daily_amounts(model, dim)
    assert len(out) == dim
    assert all(v >= 0 for v in out), "输出日量不得为负"
    assert sum(out) == sum(model), "月末总量须与原档相等"
    cum = 0
    for d in range(1, dim + 1):
        cum += out[d - 1]
        exact = interp.cumulative_at(model, d, dim)
        assert abs(Fraction(cum) - exact) <= Fraction(1, 2), (
            f"{year}-{month:02d} 日界 {d}：累计 {cum} 与插值 {exact} 相差超半毫米")


def test_random_months():
    rng = random.Random(20261128)
    for year, month in YEAR_MONTHS:
        for _ in range(30):
            model = [rng.randint(0, 60) for _ in range(30)]
            check_properties(model, year, month)


def test_bursty_months():
    rng = random.Random(7)
    for year, month in YEAR_MONTHS:
        for _ in range(30):
            model = [0] * 30
            for _ in range(rng.randint(1, 4)):
                model[rng.randrange(30)] += rng.randint(1, 200)
            check_properties(model, year, month)


def test_all_zero():
    for year, month in YEAR_MONTHS:
        dim = interp.days_in_month(year, month)
        assert interp.gregorian_daily_amounts([0] * 30, dim) == [0] * dim


def test_same_length_month_is_identity():
    # 公历 30 天的月（如 4 月）：日界与模式日界对齐，输出等于原档
    model = [5, 0, 17, 3, 0, 0, 42, 1, 1, 1, 8, 0, 0, 9, 2,
             0, 11, 0, 0, 6, 13, 0, 4, 0, 0, 7, 0, 2, 0, 10]
    assert interp.gregorian_daily_amounts(model, 30) == model


def test_single_spike_31_day_month():
    # 仅模式第 1 天 30mm，公历 31 天：日界 1 对应模式时刻 30/31
    model = [30] + [0] * 29
    out = interp.gregorian_daily_amounts(model, 31)
    assert sum(out) == 30
    assert out[0] == 29  # round(30 * 30/31) = round(29.03) = 29
    assert out[1] == 1
    assert out[2:] == [0] * 29


def test_uniform_28_day_month():
    # 每天 3mm 共 90mm，压进 28 天：累计按 90d/28 插值
    out = interp.gregorian_daily_amounts([3] * 30, 28)
    assert sum(out) == 90
    assert all(v in (3, 4) for v in out)


def test_invalid_inputs():
    with pytest.raises(ValueError):
        interp.gregorian_daily_amounts([1] * 29, 30)  # 不足 30 天
    with pytest.raises(ValueError):
        interp.gregorian_daily_amounts([-1] + [0] * 29, 30)  # 负值
