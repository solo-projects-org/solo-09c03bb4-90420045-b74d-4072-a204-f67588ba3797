"""SQLite 存储层：按（年, 月, 修订号）保存模式日量。

* 分批提交：同一（年, 月, 修订号）可跨多批补齐到 30 天，各修订相互独立；
* 同版同日异值 → 整批退回（单事务原子回滚），已存档数据不受影响；
* 同版同日同值 → 幂等接受，不重复计数；
* 范围查询在单个读事务内完成，一次查询看到同一已提交状态。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import date
from typing import Iterable

MODEL_DAYS = 30

SCHEMA = """
CREATE TABLE IF NOT EXISTS revisions (
    year       INTEGER NOT NULL,
    month      INTEGER NOT NULL CHECK (month BETWEEN 1 AND 12),
    revision   INTEGER NOT NULL CHECK (revision >= 1),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (year, month, revision)
);
CREATE TABLE IF NOT EXISTS model_days (
    year     INTEGER NOT NULL,
    month    INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    day      INTEGER NOT NULL CHECK (day BETWEEN 1 AND 30),
    rain_mm  INTEGER NOT NULL CHECK (rain_mm >= 0),
    PRIMARY KEY (year, month, revision, day),
    FOREIGN KEY (year, month, revision)
        REFERENCES revisions (year, month, revision)
);
"""


class ConflictError(Exception):
    """同版同日异值冲突。conflicts: [{day, stored_rain_mm, submitted_rain_mm}]"""

    def __init__(self, conflicts: list[dict]):
        super().__init__(f"{len(conflicts)} 个同版同日异值冲突")
        self.conflicts = conflicts


_init_lock = threading.Lock()
_initialized: set[str] = set()


def db_path() -> str:
    return os.environ.get("RAIN_DB_PATH", os.path.join("data", "rain.db"))


def connect() -> sqlite3.Connection:
    """打开连接（autocommit，事务由本模块显式控制），并按需建库建表。"""
    path = db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    with _init_lock:
        if path not in _initialized:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            _initialized.add(path)
    return conn


def submit_batch(
    year: int, month: int, revision: int, records: Iterable[tuple[int, int]]
) -> dict:
    """提交一批（模式日号, 雨量）。records 批内已去重；整批原子写入。

    同版同日异值 → 抛 ConflictError，事务回滚，原供数照常。
    """
    records = list(records)
    conn = connect()
    begun = False
    try:
        conn.execute("BEGIN IMMEDIATE")  # 写事务，保证检查与写入原子
        begun = True
        stored = {
            r["day"]: r["rain_mm"]
            for r in conn.execute(
                "SELECT day, rain_mm FROM model_days "
                "WHERE year=? AND month=? AND revision=?",
                (year, month, revision),
            )
        }
        conflicts = [
            {"day": d, "stored_rain_mm": stored[d], "submitted_rain_mm": v}
            for d, v in records
            if d in stored and stored[d] != v
        ]
        if conflicts:
            conn.execute("ROLLBACK")
            begun = False
            raise ConflictError(conflicts)
        conn.execute(
            "INSERT OR IGNORE INTO revisions (year, month, revision) VALUES (?, ?, ?)",
            (year, month, revision),
        )
        inserted = 0
        for d, v in records:
            if d not in stored:
                conn.execute(
                    "INSERT INTO model_days (year, month, revision, day, rain_mm) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (year, month, revision, d, v),
                )
                inserted += 1
        conn.execute(
            "UPDATE revisions SET updated_at = datetime('now') "
            "WHERE year=? AND month=? AND revision=?",
            (year, month, revision),
        )
        days_reported = conn.execute(
            "SELECT COUNT(*) AS c FROM model_days "
            "WHERE year=? AND month=? AND revision=?",
            (year, month, revision),
        ).fetchone()["c"]
        conn.execute("COMMIT")
        begun = False
    except ConflictError:
        raise
    except Exception:
        if begun:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()

    present = set(stored) | {d for d, _ in records}
    return {
        "year": year,
        "month": month,
        "revision": revision,
        "inserted": inserted,
        "already_present": len(records) - inserted,
        "days_reported": days_reported,
        "complete": days_reported == MODEL_DAYS,
        "missing_days": [d for d in range(1, MODEL_DAYS + 1) if d not in present],
    }


def _fetch_month(conn: sqlite3.Connection, year: int, month: int,
                 revision: int | None) -> dict:
    """在已有事务内取一个（年, 月）的供数状态。"""
    rows = conn.execute(
        "SELECT revision, day, rain_mm FROM model_days "
        "WHERE year=? AND month=? ORDER BY revision, day",
        (year, month),
    ).fetchall()
    by_rev: dict[int, dict[int, int]] = {}
    for r in rows:
        by_rev.setdefault(r["revision"], {})[r["day"]] = r["rain_mm"]

    base = {"year": year, "month": month}
    if revision is not None:  # 凭修订号复取
        days = by_rev.get(revision)
        if days is None:
            return {**base, "status": "missing", "revision": revision,
                    "days_reported": 0,
                    "detail": f"修订 {revision} 无该月记录"}
        if len(days) < MODEL_DAYS:
            return {**base, "status": "incomplete", "revision": revision,
                    "days_reported": len(days),
                    "detail": f"修订 {revision} 仅报 {len(days)}/{MODEL_DAYS} 天，未补齐"}
        return {**base, "status": "ok", "revision": revision,
                "days_reported": MODEL_DAYS,
                "model_daily": [days[d] for d in range(1, MODEL_DAYS + 1)]}

    complete = [rev for rev, days in by_rev.items() if len(days) == MODEL_DAYS]
    if not complete:  # 缺报：无完整修订可取
        reported = max((len(d) for d in by_rev.values()), default=0)
        detail = "该月无任何记录" if not by_rev else "该月无完整修订（均未补齐 30 天）"
        return {**base, "status": "missing", "revision": None,
                "days_reported": reported, "detail": detail}
    rev = max(complete)  # 默认取最高的完整修订
    days = by_rev[rev]
    return {**base, "status": "ok", "revision": rev,
            "days_reported": MODEL_DAYS,
            "model_daily": [days[d] for d in range(1, MODEL_DAYS + 1)]}


def fetch_range(start: date, end: date, revision: int | None) -> list[dict]:
    """单个读事务内取回 [start, end] 覆盖的各月状态（同一已提交快照）。"""
    conn = connect()
    try:
        conn.execute("BEGIN")
        out = []
        y, m = start.year, start.month
        while (y, m) <= (end.year, end.month):
            out.append(_fetch_month(conn, y, m, revision))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        conn.execute("COMMIT")
        return out
    finally:
        conn.close()


def month_revisions(year: int, month: int) -> list[dict]:
    """某月全部修订的存档情况。"""
    conn = connect()
    try:
        conn.execute("BEGIN")
        rows = conn.execute(
            "SELECT r.revision, r.created_at, r.updated_at, "
            "       COUNT(d.day) AS days_reported "
            "FROM revisions r "
            "LEFT JOIN model_days d "
            "  ON d.year=r.year AND d.month=r.month AND d.revision=r.revision "
            "WHERE r.year=? AND r.month=? "
            "GROUP BY r.revision ORDER BY r.revision",
            (year, month),
        ).fetchall()
        conn.execute("COMMIT")
        return [
            {
                "revision": r["revision"],
                "days_reported": r["days_reported"],
                "complete": r["days_reported"] == MODEL_DAYS,
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
    finally:
        conn.close()
