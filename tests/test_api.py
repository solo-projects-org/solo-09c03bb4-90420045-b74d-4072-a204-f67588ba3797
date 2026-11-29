"""API 端到端测试：补报、整批退回、取数、修订复取、范围一致性。"""
from __future__ import annotations

from fractions import Fraction

import pytest
from fastapi.testclient import TestClient

from app import interp


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("RAIN_DB_PATH", str(tmp_path / "test.db"))
    from app.main import app
    return TestClient(app)


def post_batch(client: TestClient, year: int, month: int, revision: int,
               records: list[dict]):
    return client.post(f"/api/v1/months/{year}/{month}/batches",
                       json={"revision": revision, "records": records})


def recs(start: int, end: int, value) -> list[dict]:
    """模式日 start..end（含），雨量常量或函数。"""
    return [{"day": d, "rain_mm": value(d) if callable(value) else value}
            for d in range(start, end + 1)]


def get_daily(client, start, end, revision=None):
    params = {"start": start, "end": end}
    if revision is not None:
        params["revision"] = revision
    resp = client.get("/api/v1/daily", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def assert_boundary_tolerance(model: list[int], days: list[dict], dim: int):
    """API 返回的日量满足：任一公历日界累计与插值相差 ≤0.5mm，月末相等。"""
    assert len(days) == dim
    cum = 0
    for d in range(1, dim + 1):
        cum += days[d - 1]["rain_mm"]
        exact = interp.cumulative_at(model, d, dim)
        assert abs(Fraction(cum) - exact) <= Fraction(1, 2)
    assert cum == sum(model)


# ---------- 补齐前后取数 ----------

def test_partial_then_complete_month(client):
    model = [(d * 7) % 23 for d in range(1, 31)]  # 一批不规则雨量

    r = post_batch(client, 2026, 3, 1, recs(1, 20, lambda d: model[d - 1]))
    assert r.status_code == 200
    body = r.json()
    assert body["complete"] is False
    assert body["days_reported"] == 20
    assert body["missing_days"] == list(range(21, 31))

    # 补齐前：默认取数 → 缺报标明，日量为 null
    data = get_daily(client, "2026-03-01", "2026-03-31")
    assert data["months"][0]["status"] == "missing"
    assert data["months"][0]["revision"] is None
    assert all(day["rain_mm"] is None for day in data["days"])
    assert len(data["days"]) == 31

    # 补齐后：正常供数，月末总量与原档相等，日界误差不超半毫米
    r = post_batch(client, 2026, 3, 1, recs(21, 30, lambda d: model[d - 1]))
    assert r.json()["complete"] is True
    data = get_daily(client, "2026-03-01", "2026-03-31")
    month = data["months"][0]
    assert month["status"] == "ok" and month["revision"] == 1
    assert month["month_total_mm"] == sum(model)
    assert_boundary_tolerance(model, data["days"], 31)


def test_leap_february(client):
    model = list(range(1, 31))  # 1..30，总量 465
    assert post_batch(client, 2024, 2, 1, recs(1, 30, lambda d: model[d - 1])).json()["complete"]
    data = get_daily(client, "2024-02-01", "2024-02-29")
    assert len(data["days"]) == 29
    assert data["months"][0]["month_total_mm"] == 465
    assert_boundary_tolerance(model, data["days"], 29)


# ---------- 同版同日异值整批退回 ----------

def test_conflicting_batch_rejected_atomically(client):
    assert post_batch(client, 2026, 3, 2, recs(1, 5, 10)).status_code == 200

    # 批内既有冲突（day3 改值）又有新天（day6）→ 整批退回，day6 不得入库
    r = post_batch(client, 2026, 3, 2,
                   [{"day": 3, "rain_mm": 99}, {"day": 6, "rain_mm": 1}])
    assert r.status_code == 409
    assert r.json()["detail"]["conflicts"] == [
        {"day": 3, "stored_rain_mm": 10, "submitted_rain_mm": 99}]

    info = client.get("/api/v1/months/2026/3").json()
    rev2 = [x for x in info["revisions"] if x["revision"] == 2][0]
    assert rev2["days_reported"] == 5  # day6 未入库，原供数照常

    # 原值幂等重报仍接受，证明存档未被改动
    r = post_batch(client, 2026, 3, 2, [{"day": 3, "rain_mm": 10}])
    assert r.status_code == 200
    assert r.json()["inserted"] == 0 and r.json()["already_present"] == 1


def test_intra_batch_conflict_rejected(client):
    assert post_batch(client, 2026, 3, 2, recs(1, 5, 10)).status_code == 200
    r = post_batch(client, 2026, 3, 2,
                   [{"day": 7, "rain_mm": 1}, {"day": 7, "rain_mm": 2}])
    assert r.status_code == 409
    info = client.get("/api/v1/months/2026/3").json()
    rev2 = [x for x in info["revisions"] if x["revision"] == 2][0]
    assert rev2["days_reported"] == 5  # day7 未入库，原供数照常


def test_idempotent_resubmission(client):
    assert post_batch(client, 2026, 3, 2, recs(1, 5, 10)).status_code == 200
    r = post_batch(client, 2026, 3, 2, recs(1, 5, 10))
    assert r.status_code == 200
    assert r.json()["inserted"] == 0
    assert r.json()["already_present"] == 5
    assert r.json()["days_reported"] == 5


# ---------- 修订选择与复取 ----------

@pytest.fixture()
def client_with_revisions(client):
    """2026-04：rev1 完整（全 2）、rev2 完整（全 5）、rev3 未补齐（全 9）。"""
    assert post_batch(client, 2026, 4, 1, recs(1, 30, 2)).json()["complete"]
    assert post_batch(client, 2026, 4, 2, recs(1, 30, 5)).json()["complete"]
    assert not post_batch(client, 2026, 4, 3, recs(1, 10, 9)).json()["complete"]
    return client


def test_default_picks_highest_complete_revision(client_with_revisions):
    data = get_daily(client_with_revisions, "2026-04-01", "2026-04-30")
    month = data["months"][0]
    assert month["status"] == "ok" and month["revision"] == 2
    assert month["month_total_mm"] == 150
    # 公历 4 月 30 天，日界对齐，日量即原档
    assert [d["rain_mm"] for d in data["days"]] == [5] * 30


def test_old_complete_revision_retrievable(client_with_revisions):
    data = get_daily(client_with_revisions, "2026-04-01", "2026-04-30", revision=1)
    assert data["months"][0]["revision"] == 1
    assert [d["rain_mm"] for d in data["days"]] == [2] * 30


def test_incomplete_revision_flagged(client_with_revisions):
    data = get_daily(client_with_revisions, "2026-04-01", "2026-04-30", revision=3)
    month = data["months"][0]
    assert month["status"] == "incomplete" and month["days_reported"] == 10
    assert all(d["rain_mm"] is None for d in data["days"])


def test_unknown_revision_flagged_missing(client_with_revisions):
    data = get_daily(client_with_revisions, "2026-04-01", "2026-04-30", revision=9)
    assert data["months"][0]["status"] == "missing"


def test_unreported_month_flagged(client_with_revisions):
    data = get_daily(client_with_revisions, "2026-05-10", "2026-05-15")
    month = data["months"][0]
    assert month["status"] == "missing" and month["year"] == 2026 and month["month"] == 5
    assert len(data["days"]) == 6
    assert all(d["rain_mm"] is None for d in data["days"])


# ---------- 范围一致性 ----------

def test_short_range_matches_full_month_slice(client_with_revisions):
    full = get_daily(client_with_revisions, "2026-04-01", "2026-04-30")
    short = get_daily(client_with_revisions, "2026-04-10", "2026-04-20")
    assert [d["rain_mm"] for d in short["days"]] == \
           [d["rain_mm"] for d in full["days"][9:20]]
    assert len(short["days"]) == 11


def test_cross_month_range_consistent(client):
    model3 = [(d * 3) % 11 for d in range(1, 31)]
    model4 = [(d * 5) % 13 for d in range(1, 31)]
    post_batch(client, 2026, 3, 1, recs(1, 30, lambda d: model3[d - 1]))
    post_batch(client, 2026, 4, 1, recs(1, 30, lambda d: model4[d - 1]))

    march = get_daily(client, "2026-03-01", "2026-03-31")
    april = get_daily(client, "2026-04-01", "2026-04-30")
    span = get_daily(client, "2026-03-15", "2026-04-15")

    assert [m["year"] for m in span["months"]] == [2026, 2026]
    span_by_date = {d["date"]: d["rain_mm"] for d in span["days"]}
    for d in march["days"][14:]:
        assert span_by_date[d["date"]] == d["rain_mm"]
    for d in april["days"][:15]:
        assert span_by_date[d["date"]] == d["rain_mm"]
    assert len(span["days"]) == 17 + 15


# ---------- 入参校验 ----------

@pytest.mark.parametrize("record", [
    {"day": 0, "rain_mm": 1},
    {"day": 31, "rain_mm": 1},
    {"day": 1, "rain_mm": -1},
    {"day": 1, "rain_mm": 1.5},
    {"day": 1, "rain_mm": "x"},
])
def test_invalid_records_rejected(client, record):
    assert post_batch(client, 2026, 6, 1, [record]).status_code == 422


def test_invalid_revision_and_month(client):
    assert post_batch(client, 2026, 6, 0, recs(1, 1, 1)).status_code == 422
    assert post_batch(client, 2026, 13, 1, recs(1, 1, 1)).status_code == 422
    r = client.get("/api/v1/daily",
                   params={"start": "2026-03-10", "end": "2026-03-01"})
    assert r.status_code == 422
    r = client.get("/api/v1/daily",
                   params={"start": "2026-01-01", "end": "2040-01-01"})
    assert r.status_code == 422  # 超范围上限


def test_healthz(client):
    assert client.get("/healthz").json() == {"status": "ok"}
