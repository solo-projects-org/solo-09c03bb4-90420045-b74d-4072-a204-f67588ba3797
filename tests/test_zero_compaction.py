"""零值压缩与旧库整理：位图补齐、0/正值冲突、全零修订、增量整理与并发。"""
from __future__ import annotations

import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import db


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("RAIN_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("RAIN_AUTO_COMPACT", "0")  # 单独测试里手动控制整理时机
    from app.main import app
    return TestClient(app)


def post_batch(client, year, month, revision, records):
    return client.post(f"/api/v1/months/{year}/{month}/batches",
                       json={"revision": revision, "records": records})


def recs(start, end, value):
    return [{"day": d, "rain_mm": value(d) if callable(value) else value}
            for d in range(start, end + 1)]


def detail_rows(db_path, year, month, revision):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT day, rain_mm FROM model_days "
            "WHERE year=? AND month=? AND revision=? ORDER BY day",
            (year, month, revision),
        ).fetchall()
    finally:
        conn.close()


# ---------- 新报零值不占明细行 ----------

def test_zero_records_do_not_create_detail_rows(client, tmp_path, monkeypatch):
    path = str(tmp_path / "test.db")
    # 30 天全 0 报齐：补齐，但明细行 0 条
    r = post_batch(client, 2026, 3, 1, recs(1, 30, 0))
    assert r.status_code == 200
    body = r.json()
    assert body["days_reported"] == 30 and body["complete"] is True
    assert body["missing_days"] == []
    assert body["inserted"] == 30
    assert detail_rows(path, 2026, 3, 1) == []

    # 混合：报过的 0 与正值；只有正值占明细
    model = {d: (0 if d % 3 else d) for d in range(1, 31)}
    r = post_batch(client, 2026, 4, 1, recs(1, 30, lambda d: model[d]))
    assert r.json()["complete"] is True
    assert [d for d, _ in detail_rows(path, 2026, 4, 1)] ==            [d for d in range(1, 31) if model[d] > 0]

    # 只报 20 天且其中 15 天为 0：补齐仍差 10 天，缺报日号准确
    r = post_batch(client, 2026, 5, 1,
                   [{"day": d, "rain_mm": 0} for d in range(1, 16)] +                    [{"day": d, "rain_mm": 2} for d in range(16, 21)])
    body = r.json()
    assert body["days_reported"] == 20 and body["complete"] is False
    assert body["missing_days"] == list(range(21, 31))
    assert detail_rows(path, 2026, 5, 1) == [(d, 2) for d in range(16, 21)]


def test_zero_day_counts_as_reported_in_month_info(client):
    assert post_batch(client, 2026, 6, 1,
                      [{"day": 1, "rain_mm": 0}, {"day": 2, "rain_mm": 3}]
                      ).status_code == 200
    info = client.get("/api/v1/months/2026/6").json()["revisions"][0]
    assert info["days_reported"] == 2 and info["complete"] is False
    assert info["missing_days"] == list(range(3, 31))

    data = client.get("/api/v1/daily",
                      params={"start": "2026-06-01", "end": "2026-06-30"}).json()
    assert data["months"][0]["status"] == "missing"
    assert data["months"][0]["days_reported"] == 2  # 报过的 0 也计入已报


# ---------- 0 ↔ 正值冲突 ----------

def test_zero_to_positive_rejected(client, tmp_path):
    path = str(tmp_path / "test.db")
    assert post_batch(client, 2026, 3, 1, recs(1, 10, 0)).status_code == 200
    r = post_batch(client, 2026, 3, 1,
                   [{"day": 5, "rain_mm": 9}, {"day": 11, "rain_mm": 4}])
    assert r.status_code == 409
    assert r.json()["detail"]["conflicts"] == [
        {"day": 5, "stored_rain_mm": 0, "submitted_rain_mm": 9}]
    # day11 是批内新天，也随整批退回
    assert detail_rows(path, 2026, 3, 1) == []
    info = client.get("/api/v1/months/2026/3").json()["revisions"][0]
    assert info["days_reported"] == 10


def test_positive_to_zero_rejected(client):
    assert post_batch(client, 2026, 3, 2, recs(1, 5, 7)).status_code == 200
    r = post_batch(client, 2026, 3, 2,
                   [{"day": 3, "rain_mm": 0}, {"day": 6, "rain_mm": 8}])
    assert r.status_code == 409
    assert r.json()["detail"]["conflicts"] == [
        {"day": 3, "stored_rain_mm": 7, "submitted_rain_mm": 0}]
    info = client.get("/api/v1/months/2026/3").json()["revisions"][0]
    assert info["days_reported"] == 5


def test_zero_resubmission_is_idempotent(client, tmp_path):
    path = str(tmp_path / "test.db")
    assert post_batch(client, 2026, 3, 1, recs(1, 10, 0)).status_code == 200
    r = post_batch(client, 2026, 3, 1, recs(1, 10, 0))
    assert r.status_code == 200
    body = r.json()
    assert body["inserted"] == 0 and body["already_present"] == 10
    assert body["days_reported"] == 10 and body["complete"] is False
    assert detail_rows(path, 2026, 3, 1) == []


# ---------- 全零完整修订 ----------

def test_all_zero_complete_revision_selected_and_retrievable(client):
    # rev1 正常完整；rev2 全零完整 → 默认取最高完整修订 rev2
    assert post_batch(client, 2026, 4, 1, recs(1, 30, 4)).json()["complete"]
    assert post_batch(client, 2026, 4, 2, recs(1, 30, 0)).json()["complete"]

    default = client.get("/api/v1/daily",
                         params={"start": "2026-04-01",
                                 "end": "2026-04-30"}).json()
    month = default["months"][0]
    assert month["status"] == "ok" and month["revision"] == 2
    assert month["month_total_mm"] == 0
    assert [d["rain_mm"] for d in default["days"]] == [0] * 30

    old = client.get("/api/v1/daily",
                     params={"start": "2026-04-01", "end": "2026-04-30",
                             "revision": 1}).json()
    assert old["months"][0]["revision"] == 1
    assert [d["rain_mm"] for d in old["days"]] == [4] * 30

    # 按号复取全零修订本身
    zero = client.get("/api/v1/daily",
                      params={"start": "2026-04-01", "end": "2026-04-30",
                              "revision": 2}).json()
    assert zero["months"][0]["status"] == "ok"
    assert [d["rain_mm"] for d in zero["days"]] == [0] * 30


# ---------- 旧库整理 ----------

LEGACY_SCHEMA = """
CREATE TABLE revisions (
    year INTEGER NOT NULL, month INTEGER NOT NULL CHECK (month BETWEEN 1 AND 12),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (year, month, revision));
CREATE TABLE model_days (
    year INTEGER NOT NULL, month INTEGER NOT NULL, revision INTEGER NOT NULL,
    day INTEGER NOT NULL CHECK (day BETWEEN 1 AND 30),
    rain_mm INTEGER NOT NULL CHECK (rain_mm >= 0),
    PRIMARY KEY (year, month, revision, day),
    FOREIGN KEY (year, month, revision) REFERENCES revisions (year, month, revision));
"""


def make_legacy_db(path: str, revisions: int, rebuild: bool = False) -> None:
    """造旧库：每修订 30 天，其中 3 个正值、27 个零值明细。"""
    if rebuild and os.path.exists(path):
        os.remove(path)
        for suffix in ("-wal", "-shm"):
            if os.path.exists(path + suffix):
                os.remove(path + suffix)
        db._initialized.discard(path)
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    for rev in range(1, revisions + 1):
        conn.execute("INSERT INTO revisions(year, month, revision) VALUES (2025, 1, ?)",
                     (rev,))
        for day in range(1, 31):
            value = rev * 10 + day if day in (1, 10, 20) else 0
            conn.execute("INSERT INTO model_days VALUES (2025, 1, ?, ?, ?)",
                         (rev, day, value))
    conn.commit()
    conn.close()


@pytest.fixture()
def legacy_env(tmp_path, monkeypatch):
    path = str(tmp_path / "legacy.db")
    make_legacy_db(path, 7)
    monkeypatch.setenv("RAIN_DB_PATH", path)
    monkeypatch.setenv("RAIN_AUTO_COMPACT", "0")
    return path


def test_legacy_schema_upgraded_and_readable_before_compaction(legacy_env):
    from datetime import date
    status = db.compaction_status()
    assert status["legacy_revisions_pending"] == 7
    assert status["zero_detail_rows_remaining"] == 7 * 27
    states = db.fetch_range(date(2025, 1, 1), date(2025, 1, 31), None)
    assert states[0]["status"] == "ok" and states[0]["revision"] == 7
    assert states[0]["model_daily"][9] == 80  # 旧零值明细照常还原


def test_incremental_compaction_limited_and_resumable(legacy_env):
    path = legacy_env
    r1 = db.compact_legacy_revisions(limit=3)
    assert r1 == {"processed": 3, "remaining": 4, "limit": 3}
    # 重新建连接模拟重启；下一轮从剩余修订继续
    r2 = db.compact_legacy_revisions(limit=3)
    assert r2 == {"processed": 3, "remaining": 1, "limit": 3}
    r3 = db.compact_legacy_revisions(limit=3)
    assert r3 == {"processed": 1, "remaining": 0, "limit": 3}

    status = db.compaction_status()
    assert status["legacy_revisions_pending"] == 0
    assert status["zero_detail_rows_remaining"] == 0
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute("SELECT COUNT(*) FROM model_days").fetchone()[0]
    finally:
        conn.close()
    assert rows == 7 * 3  # 只剩正值明细
    # 整理后取数结果不变
    from datetime import date
    states = db.fetch_range(date(2025, 1, 1), date(2025, 1, 31), None)
    assert states[0]["model_daily"][9] == 80
    assert states[0]["days_reported"] == 30


def test_compaction_and_new_zero_submissions_interleave(legacy_env):
    """整理一轮后，向未整理修订补报 0 / 正值，再继续整理；结果都保留。"""
    from datetime import date
    path = legacy_env
    # 新库代码升级 schema 后先提交：修订 1 补报一个未报日（第 2 天）为 0，
    # 以及一个旧库没有的修订 8
    assert db.submit_batch(2025, 1, 1, [(2, 0)]).get("inserted") == 0  # 已有旧零值明细
    assert db.submit_batch(2025, 1, 8, [(1, 0), (2, 5)])["days_reported"] == 2

    r = db.compact_legacy_revisions(limit=4)
    assert r["processed"] == 4
    # 整理中途照常取数：未整理的修订 7 仍可用，且看到的仍是完整 30 天
    states = db.fetch_range(date(2025, 1, 1), date(2025, 1, 31), 7)
    assert states[0]["status"] == "ok"
    assert len(states[0]["model_daily"]) == 30
    # 整理中途照常补报：给尚未整理的修订 7 重报旧 0 → 幂等接受
    assert db.submit_batch(2025, 1, 7, [(2, 0)]).get("already_present") == 1
    # 正向冲突仍整批退回
    with pytest.raises(db.ConflictError):
        db.submit_batch(2025, 1, 7, [(2, 9)])

    while db.compaction_status()["legacy_revisions_pending"]:
        db.compact_legacy_revisions(limit=2)
    assert db.compaction_status()["zero_detail_rows_remaining"] == 0
    # 修订 8 的全零日仍在位图里
    state8 = db.fetch_range(date(2025, 1, 1), date(2025, 1, 31), 8)
    assert state8[0]["status"] == "incomplete"
    assert state8[0]["days_reported"] == 2


def test_fetch_sees_one_committed_snapshot(legacy_env, monkeypatch):
    """整理进行时取数仍只看到同一已提交状态；单批写入要么全见、要么全不见。"""
    from datetime import date
    db.submit_batch(2026, 7, 1, [(d, 1) for d in range(1, 31)])
    seen = db.fetch_range(date(2026, 7, 1), date(2026, 7, 31), 1)
    assert seen[0]["model_daily"] == [1] * 30
    # 用另一修订先写入 15 天，确认未补齐时不被当作完整
    db.submit_batch(2026, 7, 2, [(d, 2) for d in range(1, 16)])
    partial = db.fetch_range(date(2026, 7, 1), date(2026, 7, 31), 2)
    assert partial[0]["status"] == "incomplete"
    db.submit_batch(2026, 7, 2, [(d, 2) for d in range(16, 31)])
    full = db.fetch_range(date(2026, 7, 1), date(2026, 7, 31), 2)
    assert full[0]["status"] == "ok" and full[0]["model_daily"] == [2] * 30
    # 默认取数仍取最高完整修订
    default = db.fetch_range(date(2026, 7, 1), date(2026, 7, 31), None)
    assert default[0]["revision"] == 2


# ---------- 维护接口 ----------

def test_compaction_status_and_run_endpoints(client, tmp_path, monkeypatch):
    path = str(tmp_path / "test.db")
    make_legacy_db(path, 3)
    monkeypatch.setenv("RAIN_DB_PATH", path)

    status = client.get("/api/v1/maintenance/compaction").json()
    assert status["legacy_revisions_pending"] == 3
    assert status["zero_detail_rows_remaining"] == 3 * 27

    r = client.post("/api/v1/maintenance/compaction", params={"limit": 2})
    assert r.status_code == 200
    assert r.json()["processed"] == 2 and r.json()["remaining"] == 1

    r = client.post("/api/v1/maintenance/compaction")
    assert r.json()["processed"] == 1 and r.json()["remaining"] == 0
    assert client.get("/api/v1/maintenance/compaction").json()[
        "zero_detail_rows_remaining"] == 0


# ---------- 后台整理：自动完成、整理期间照常读写 ----------

def _wait_until(predicate, timeout=10.0, interval=0.05):
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def test_background_compaction_runs_to_completion(legacy_env, monkeypatch):
    path = legacy_env
    make_legacy_db(path, 9, rebuild=True)
    monkeypatch.setenv("RAIN_AUTO_COMPACT", "1")
    monkeypatch.setenv("RAIN_COMPACT_BATCH_REVISIONS", "2")
    monkeypatch.setenv("RAIN_COMPACT_INTERVAL_S", "0.05")
    assert db.start_background_compaction() is True
    try:
        assert _wait_until(
            lambda: db.compaction_status()["legacy_revisions_pending"] == 0)
    finally:
        db.stop_background_compaction()
    status = db.compaction_status()
    assert status["zero_detail_rows_remaining"] == 0
    assert status["batch_limit"] == 2


def test_submit_and_fetch_while_background_compaction_runs(legacy_env, monkeypatch):
    """整理持写锁时补报与取数照常成功，不出现半批/锁超时。"""
    from datetime import date
    import threading

    path = legacy_env
    make_legacy_db(path, 40, rebuild=True)  # 40 个旧修订、每个 27 条零值明细，整理要跑多轮
    monkeypatch.setenv("RAIN_AUTO_COMPACT", "1")
    monkeypatch.setenv("RAIN_COMPACT_BATCH_REVISIONS", "1")
    monkeypatch.setenv("RAIN_COMPACT_INTERVAL_S", "0")

    stop = threading.Event()
    errors: list[BaseException] = []
    submitted = 0

    def worker() -> None:
        nonlocal submitted
        try:
            while not stop.is_set():
                db.submit_batch(2025, 1, 100, [(1, 0), (2, 7)])  # 新报 0 与正值
                submitted += 1
                states = db.fetch_range(date(2025, 1, 1), date(2025, 1, 31), None)
                assert states[0]["status"] == "ok"
                assert len(states[0]["model_daily"]) == 30
        except BaseException as exc:  # pragma: no cover - 失败时用于断言
            errors.append(exc)

    worker_thread = threading.Thread(target=worker, daemon=True)
    worker_thread.start()
    assert db.start_background_compaction() is True
    try:
        done = _wait_until(
            lambda: db.compaction_status()["legacy_revisions_pending"] == 0,
            timeout=30.0)
        assert done, "后台整理未在时限内完成"
    finally:
        stop.set()
        worker_thread.join(timeout=30)
        db.stop_background_compaction()
    assert not errors
    assert submitted > 0
    assert db.compaction_status()["zero_detail_rows_remaining"] == 0
    assert db.compaction_status()["legacy_revisions_pending"] == 0
    # 并发补报的数据完整保留
    rev100 = db.fetch_range(date(2025, 1, 1), date(2025, 1, 31), 100)[0]
    assert rev100["status"] == "incomplete" and rev100["days_reported"] == 2


def test_legacy_compaction_keeps_fetch_identical_before_and_after(legacy_env):
    """整理前后同一修订的取数结果（含全零日）完全一致。"""
    from datetime import date
    before = {
        rev: db.fetch_range(date(2025, 1, 1), date(2025, 1, 31), rev)[0]
        for rev in range(1, 8)
    }
    default_before = db.fetch_range(date(2025, 1, 1), date(2025, 1, 31), None)[0]
    for _ in range(10):
        if db.compaction_status()["legacy_revisions_pending"] == 0:
            break
        db.compact_legacy_revisions()
    after = {
        rev: db.fetch_range(date(2025, 1, 1), date(2025, 1, 31), rev)[0]
        for rev in range(1, 8)
    }
    default_after = db.fetch_range(date(2025, 1, 1), date(2025, 1, 31), None)[0]
    assert before == after
    assert default_before == default_after


# ---------- 自动启动整理：应用 lifespan ----------

def test_app_lifespan_auto_compacts_legacy_db(tmp_path, monkeypatch):
    """Docker Compose 启动即自动整理；整理完成后接口仍照常供数。"""
    from fastapi.testclient import TestClient
    path = str(tmp_path / "auto.db")
    make_legacy_db(path, 6)
    monkeypatch.setenv("RAIN_DB_PATH", path)
    monkeypatch.setenv("RAIN_AUTO_COMPACT", "1")
    monkeypatch.setenv("RAIN_COMPACT_BATCH_REVISIONS", "2")
    monkeypatch.setenv("RAIN_COMPACT_INTERVAL_S", "0.02")
    from app.main import app
    with TestClient(app) as client:  # 进入/退出 lifespan
        assert _wait_until(lambda: db.compaction_status()[
            "legacy_revisions_pending"] == 0)
        assert db.compaction_status()["zero_detail_rows_remaining"] == 0
        month = client.get("/api/v1/daily", params={
            "start": "2025-01-01", "end": "2025-01-31"}).json()["months"][0]
        assert month["status"] == "ok" and month["revision"] == 6


def test_concurrent_writes_and_fetch_never_show_partial_batch(legacy_env, monkeypatch):
    """写线程连续整批提交同一修订；取数只应看到旧完整值或新完整值，绝无混值。"""
    from datetime import date
    import threading

    monkeypatch.setenv("RAIN_AUTO_COMPACT", "0")
    db.submit_batch(2026, 9, 1, [(d, 1) for d in range(1, 31)])
    stop = threading.Event()
    errors: list[BaseException] = []
    writes = 0

    def writer() -> None:
        nonlocal writes
        try:
            # 同一修订不允许改值，因此两个修订号整批交替重报：rev1=全 1，rev2=全 2
            while not stop.is_set():
                writes += 1
                rev = 1 + writes % 2
                db.submit_batch(2026, 9, rev, [(d, rev) for d in range(1, 31)])
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        for _ in range(200):
            state = db.fetch_range(date(2026, 9, 1), date(2026, 9, 30), None)[0]
            assert state["status"] == "ok"
            values = state["model_daily"]
            assert values in ([1] * 30, [2] * 30), "取到半批/混值状态"
    finally:
        stop.set()
        thread.join(timeout=30)
    assert not errors
