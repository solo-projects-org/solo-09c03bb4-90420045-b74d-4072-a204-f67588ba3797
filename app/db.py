"""SQLite 存储层：按（年, 月, 修订号）保存模式日量。

存储约定（v2）：

* 报过的日子记录在 `revisions.reported_mask` 的 30 位位图里（模式日 d 对应第 d-1 位），
  因此一整批零值只需一个整数，不再逐日占 `model_days` 明细行；
* `model_days` 只保存**大于 0** 的明细；某天报 0 或未报，靠位图与明细共同还原：
  值 = 有明细则取明细值，否则 0；是否报过 = 位图有该位或有明细；
* 旧库由增量整理迁移：每轮写事务最多处理固定数量的未整理修订，
  把旧零值明细折算进位图后删除；进度落在整理标记上，重启可继续。
  提交/整理同时推进位图，因此未整理修订的位图可能已含本次报过的日。

语义规则：
* 分批提交：同一（年, 月, 修订号）可跨多批补齐到 30 天，各修订相互独立；
* 报过 0 的天计入补齐，没报的天仍算缺报；
* 同版同日异值（含 0 ↔ 正值）→ 整批退回（单事务原子回滚），已存档数据不受影响；
* 同版同日同值（含重报 0）→ 幂等接受，不重复计数；
* 范围查询在单个读事务内完成，一次查询看到同一已提交状态。
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from datetime import date
from typing import Iterable

MODEL_DAYS = 30

SCHEMA = """
CREATE TABLE IF NOT EXISTS revisions (
    year          INTEGER NOT NULL,
    month         INTEGER NOT NULL CHECK (month BETWEEN 1 AND 12),
    revision      INTEGER NOT NULL CHECK (revision >= 1),
    reported_mask INTEGER NOT NULL DEFAULT 0,
    compacted     INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (year, month, revision)
);
CREATE TABLE IF NOT EXISTS model_days (
    year     INTEGER NOT NULL,
    month    INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    day      INTEGER NOT NULL CHECK (day BETWEEN 1 AND 30),
    rain_mm  INTEGER NOT NULL CHECK (rain_mm > 0),
    PRIMARY KEY (year, month, revision, day),
    FOREIGN KEY (year, month, revision)
        REFERENCES revisions (year, month, revision)
);
"""

# 旧库升级：只给 revisions 补列；model_days 的 CHECK 约束无法原地修改，
# 因此旧库中已有的 0 值明细由 compact_legacy_revisions 清掉。
_MIGRATION_COLUMNS = (
    ("reported_mask", "ALTER TABLE revisions "
                      "ADD COLUMN reported_mask INTEGER NOT NULL DEFAULT 0"),
    ("compacted", "ALTER TABLE revisions "
                  "ADD COLUMN compacted INTEGER NOT NULL DEFAULT 0"),
)


def _bits(day: int) -> int:
    return 1 << (day - 1)


def _mask_of(day_rows: Iterable[sqlite3.Row]) -> int:
    mask = 0
    for row in day_rows:
        mask |= _bits(row["day"])
    return mask


def _days_of_mask(mask: int) -> set[int]:
    return {day for day in range(1, MODEL_DAYS + 1) if mask & _bits(day)}


class ConflictError(Exception):
    """同版同日异值冲突。conflicts: [{day, stored_rain_mm, submitted_rain_mm}]"""

    def __init__(self, conflicts: list[dict]):
        super().__init__(f"{len(conflicts)} 个同版同日异值冲突")
        self.conflicts = conflicts


_init_lock = threading.Lock()
_initialized: set[str] = set()


def db_path() -> str:
    return os.environ.get("RAIN_DB_PATH", os.path.join("data", "rain.db"))


def _upgrade_schema(conn: sqlite3.Connection) -> None:
    """建表，并把旧库的 revisions 表升级到带位图/整理标记的结构。"""
    conn.executescript(SCHEMA)
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(revisions)")}
    for name, ddl in _MIGRATION_COLUMNS:
        if name in columns:
            continue
        try:
            conn.execute(ddl)
        except sqlite3.OperationalError as exc:  # 另一进程已抢先加列
            if "duplicate column" not in str(exc).lower():
                raise
    conn.execute("PRAGMA user_version = 2")


def connect() -> sqlite3.Connection:
    """打开连接（autocommit，事务由本模块显式控制），并按需建库/升级表结构。"""
    path = db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    with _init_lock:
        if path not in _initialized:
            conn.execute("PRAGMA journal_mode = WAL")
            _upgrade_schema(conn)
            _initialized.add(path)
    return conn


def _stored_values(conn: sqlite3.Connection, year: int, month: int,
                   revision: int, mask: int) -> dict[int, int]:
    """该修订已报日子的值：明细里有取值，位图里但无明细的天为 0。"""
    rows = conn.execute(
        "SELECT day, rain_mm FROM model_days "
        "WHERE year=? AND month=? AND revision=?",
        (year, month, revision),
    ).fetchall()
    values = {r["day"]: r["rain_mm"] for r in rows}
    for day in _days_of_mask(mask):
        values.setdefault(day, 0)
    return values


def submit_batch(
    year: int, month: int, revision: int, records: Iterable[tuple[int, int]]
) -> dict:
    """提交一批（模式日号, 雨量）。records 批内已去重；整批原子写入。

    新报的 0 只写入修订位图，不占 model_days 明细行。同版同日异值
    （含 0 ↔ 正值）→ 抛 ConflictError，事务回滚，原供数照常。
    """
    records = list(records)
    conn = connect()
    begun = False
    try:
        conn.execute("BEGIN IMMEDIATE")  # 写事务，保证检查与写入原子
        begun = True
        rev = conn.execute(
            "SELECT reported_mask, compacted FROM revisions "
            "WHERE year=? AND month=? AND revision=?",
            (year, month, revision),
        ).fetchone()
        old_mask = int(rev["reported_mask"] or 0) if rev is not None else 0
        stored = _stored_values(conn, year, month, revision, old_mask) \
            if rev is not None else {}

        conflicts = [
            {"day": d, "stored_rain_mm": stored[d], "submitted_rain_mm": v}
            for d, v in records
            if d in stored and stored[d] != v
        ]
        if conflicts:
            conn.execute("ROLLBACK")
            begun = False
            raise ConflictError(conflicts)

        new_mask = old_mask
        for d, _ in records:
            new_mask |= _bits(d)

        if rev is None:
            conn.execute(
                "INSERT INTO revisions "
                "(year, month, revision, reported_mask, compacted) "
                "VALUES (?, ?, ?, ?, 1)",
                (year, month, revision, new_mask),
            )
        else:
            # 旧库尚未整理时保持 compacted=0，交给增量整理收尾；
            # 本次提交触及的零值明细已就地删除。
            conn.execute(
                "UPDATE revisions SET reported_mask=?, updated_at=datetime('now') "
                "WHERE year=? AND month=? AND revision=?",
                (new_mask, year, month, revision),
            )

        inserted = 0
        for d, v in records:
            if d not in stored:
                inserted += 1
                if v > 0:
                    conn.execute(
                        "INSERT INTO model_days "
                        "(year, month, revision, day, rain_mm) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (year, month, revision, d, v),
                    )
                # v == 0：只留位图，不占明细行
            elif v == 0:
                # 幂等重报 0；若旧库仍有该天零值明细，顺手折算进位图
                conn.execute(
                    "DELETE FROM model_days "
                    "WHERE year=? AND month=? AND revision=? AND day=? AND rain_mm=0",
                    (year, month, revision, d),
                )

        days_reported = len(stored) + inserted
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


def _load_month_states(conn: sqlite3.Connection, year: int,
                       month: int) -> dict[int, dict]:
    """读取某月全部修订：位图 + 非零明细 + 从明细补出的位。"""
    revs = conn.execute(
        "SELECT revision, reported_mask, compacted, created_at, updated_at "
        "FROM revisions WHERE year=? AND month=?",
        (year, month),
    ).fetchall()
    states: dict[int, dict] = {
        r["revision"]: {
            "mask": int(r["reported_mask"] or 0),
            "values": {},
            "compacted": r["compacted"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        for r in revs
    }
    rows = conn.execute(
        "SELECT revision, day, rain_mm FROM model_days "
        "WHERE year=? AND month=? ORDER BY revision, day",
        (year, month),
    ).fetchall()
    for r in rows:
        # 正常库外键保证修订存在；旧库/手工数据里的孤立明细也一并兜住
        state = states.setdefault(
            r["revision"],
            {"mask": 0, "values": {}, "compacted": 0,
             "created_at": "", "updated_at": ""},
        )
        state["values"][r["day"]] = r["rain_mm"]
        state["mask"] |= _bits(r["day"])
    for state in states.values():
        for day in _days_of_mask(state["mask"]):
            state["values"].setdefault(day, 0)
    return states


def _fetch_month(conn: sqlite3.Connection, year: int, month: int,
                 revision: int | None) -> dict:
    """在已有事务内取一个（年, 月）的供数状态。"""
    states = _load_month_states(conn, year, month)
    base = {"year": year, "month": month}
    if revision is not None:  # 凭修订号复取
        state = states.get(revision)
        if state is None:
            return {**base, "status": "missing", "revision": revision,
                    "days_reported": 0,
                    "detail": f"修订 {revision} 无该月记录"}
        days = state["values"]
        if len(days) < MODEL_DAYS:
            return {**base, "status": "incomplete", "revision": revision,
                    "days_reported": len(days),
                    "detail": f"修订 {revision} 仅报 {len(days)}/{MODEL_DAYS} 天，未补齐"}
        return {**base, "status": "ok", "revision": revision,
                "days_reported": MODEL_DAYS,
                "model_daily": [days[d] for d in range(1, MODEL_DAYS + 1)]}

    complete = [rev for rev, state in states.items()
                if len(state["values"]) == MODEL_DAYS]
    if not complete:  # 缺报：无完整修订可取
        reported = max((len(s["values"]) for s in states.values()), default=0)
        detail = "该月无任何记录" if not states else "该月无完整修订（均未补齐 30 天）"
        return {**base, "status": "missing", "revision": None,
                "days_reported": reported, "detail": detail}
    rev = max(complete)  # 默认取最高的完整修订（全零完整修订同样参与）
    days = states[rev]["values"]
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
    """某月全部修订的存档情况（含已报天数、缺报日号）。"""
    conn = connect()
    try:
        conn.execute("BEGIN")
        states = _load_month_states(conn, year, month)
        out = []
        for rev, state in sorted(states.items()):
            days_reported = len(state["values"])
            missing = [d for d in range(1, MODEL_DAYS + 1)
                       if d not in state["values"]]
            out.append({
                "revision": rev,
                "days_reported": days_reported,
                "complete": days_reported == MODEL_DAYS,
                "missing_days": missing,
                "created_at": state["created_at"],
                "updated_at": state["updated_at"],
            })
        conn.execute("COMMIT")
        return out
    finally:
        conn.close()


# ---------- 旧库零值明细的增量整理 ----------

def compact_batch_limit() -> int:
    """单次整理写事务最多处理的旧修订数（可配置，默认 50）。"""
    raw = os.environ.get("RAIN_COMPACT_BATCH_REVISIONS", "50")
    try:
        return max(1, int(raw))
    except ValueError:
        return 50


def compact_legacy_revisions(limit: int | None = None,
                             max_seconds: float | None = None) -> dict:
    """执行一次整理：在单个写事务内最多处理 limit 个未整理的旧修订。

    对每个旧修订：把已报日号（含 0 值明细）写入位图，删除零值明细，
    最后置 compacted=1。事务中途失败则整轮回滚；成功处理过的修订
    已持久化标记，重启后从剩余修订继续。max_seconds 用于后台线程
    限制单轮写锁占用时长，超时则在下一轮继续。
    """
    started = time.monotonic()
    if limit is None:
        limit = compact_batch_limit()
    if limit < 1:
        raise ValueError("limit 必须为正整数")
    conn = connect()
    begun = False
    try:
        conn.execute("BEGIN IMMEDIATE")  # 单次整理持写锁
        begun = True
        revs = conn.execute(
            "SELECT year, month, revision, reported_mask FROM revisions "
            "WHERE compacted=0 ORDER BY year, month, revision LIMIT ?",
            (limit,),
        ).fetchall()
        processed = 0
        # 这批修订的零值明细一次删掉；同时把它们的日号折进位图
        for rev in revs:
            if max_seconds is not None and processed and \
                    time.monotonic() - started >= max_seconds:
                break
            key = (rev["year"], rev["month"], rev["revision"])
            zero_days = conn.execute(
                "SELECT day FROM model_days "
                "WHERE year=? AND month=? AND revision=? AND rain_mm=0",
                key,
            ).fetchall()
            mask = int(rev["reported_mask"] or 0) | _mask_of(zero_days)
            conn.execute(
                "DELETE FROM model_days "
                "WHERE year=? AND month=? AND revision=? AND rain_mm=0", key)
            conn.execute(
                "UPDATE revisions SET reported_mask=?, compacted=1 "
                "WHERE year=? AND month=? AND revision=?",
                (mask, *key),
            )
            processed += 1
        remaining = conn.execute(
            "SELECT COUNT(*) AS c FROM revisions WHERE compacted=0"
        ).fetchone()["c"]
        conn.execute("COMMIT")
        begun = False
        return {"processed": processed, "remaining": remaining, "limit": limit}
    except Exception:
        if begun:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()


def compaction_status() -> dict:
    """查看旧库整理进度与残留零值明细行数。"""
    conn = connect()
    try:
        conn.execute("BEGIN")
        revs = conn.execute(
            "SELECT COUNT(*) AS total, "
            "       COALESCE(SUM(CASE WHEN compacted=0 THEN 1 ELSE 0 END), 0) AS pending "
            "FROM revisions"
        ).fetchone()
        zero_rows = conn.execute(
            "SELECT COUNT(*) AS c FROM model_days WHERE rain_mm=0"
        ).fetchone()["c"]
        conn.execute("COMMIT")
        return {
            "revisions_total": revs["total"],
            "legacy_revisions_pending": revs["pending"],
            "zero_detail_rows_remaining": zero_rows,
            "batch_limit": compact_batch_limit(),
        }
    finally:
        conn.close()


# ---------- 后台增量整理 ----------

_compact_guard = threading.Lock()
_compact_stop: threading.Event | None = None
_compact_thread: threading.Thread | None = None
log = logging.getLogger("rain.compact")


def start_background_compaction() -> bool:
    """启动后台整理线程；RAIN_AUTO_COMPACT=0 时关闭。返回是否已启动。"""
    global _compact_stop, _compact_thread
    if os.environ.get("RAIN_AUTO_COMPACT", "1").lower() in ("0", "false", "no", "off"):
        return False
    with _compact_guard:
        if _compact_thread is not None and _compact_thread.is_alive():
            return False
        stop = threading.Event()
        interval_raw = os.environ.get("RAIN_COMPACT_INTERVAL_S", "1.0")
        try:
            interval = max(0.0, float(interval_raw))
        except ValueError:
            interval = 1.0

        def run() -> None:
            while not stop.is_set():
                try:
                    result = compact_legacy_revisions(max_seconds=0.2)
                except Exception:  # 数据库暂不可用等，稍后重试
                    log.exception("旧库整理失败，稍后重试")
                    stop.wait(max(interval, 1.0))
                    continue
                if result["processed"] == 0 or result["remaining"] == 0:
                    return
                stop.wait(interval)

        thread = threading.Thread(target=run, name="rain-compact", daemon=True)
        _compact_stop, _compact_thread = stop, thread
        thread.start()
        return True


def stop_background_compaction() -> None:
    """通知后台整理线程退出，并等待当前单轮事务收尾（最多 2 秒）。"""
    global _compact_stop, _compact_thread
    with _compact_guard:
        stop, thread = _compact_stop, _compact_thread
        _compact_stop, _compact_thread = None, None
    if stop is not None:
        stop.set()
    if thread is not None and thread.is_alive():
        thread.join(timeout=2.0)
