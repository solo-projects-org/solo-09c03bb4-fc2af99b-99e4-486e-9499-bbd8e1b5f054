"""SQLite 访问层。

包含两个库：
* 旧货运数仓 ``legacy_warehouse.db``：货站表 + 运单表，运单通过 ``station_code``
  与货站当前站码关联；另有一行保存“空闲码”（旧库允许借用的中转码）。
* 换码进度库 ``swap_progress.db``：换码单与每步进度（状态机）。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

from .config import settings

# ---------------------------------------------------------------------------
# 旧库 schema
# ---------------------------------------------------------------------------
LEGACY_SCHEMA = """
CREATE TABLE IF NOT EXISTS stations (
    station_id   INTEGER PRIMARY KEY,
    station_code TEXT NOT NULL UNIQUE,
    station_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS waybills (
    waybill_no   TEXT PRIMARY KEY,
    station_id   INTEGER NOT NULL,
    station_code TEXT NOT NULL,
    FOREIGN KEY (station_id) REFERENCES stations(station_id)
);

CREATE INDEX IF NOT EXISTS idx_waybills_station_id ON waybills(station_id);

-- 旧库当前可借的空闲码：一行一列；NULL 表示当前没有空闲码
CREATE TABLE IF NOT EXISTS free_code_state (
    id        INTEGER PRIMARY KEY CHECK (id = 1),
    free_code TEXT
);

-- 旧库变更版本号：由下面的触发器在 stations/waybills/free_code_state
-- 发生任何 INSERT/UPDATE/DELETE（包括本服务之外的直接补录）时递增。
-- 接单流程据此做“计数快照之后、登记之前旧库是否又有提交”的廉价复核。
CREATE TABLE IF NOT EXISTS legacy_meta (
    id       INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO legacy_meta(id, revision) VALUES (1, 0);

CREATE TRIGGER IF NOT EXISTS trg_legacy_meta_waybills_ins
AFTER INSERT ON waybills
BEGIN
    UPDATE legacy_meta SET revision = revision + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_legacy_meta_waybills_upd
AFTER UPDATE ON waybills
BEGIN
    UPDATE legacy_meta SET revision = revision + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_legacy_meta_waybills_del
AFTER DELETE ON waybills
BEGIN
    UPDATE legacy_meta SET revision = revision + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_legacy_meta_stations_ins
AFTER INSERT ON stations
BEGIN
    UPDATE legacy_meta SET revision = revision + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_legacy_meta_stations_upd
AFTER UPDATE ON stations
BEGIN
    UPDATE legacy_meta SET revision = revision + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_legacy_meta_stations_del
AFTER DELETE ON stations
BEGIN
    UPDATE legacy_meta SET revision = revision + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_legacy_meta_free_ins
AFTER INSERT ON free_code_state
BEGIN
    UPDATE legacy_meta SET revision = revision + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_legacy_meta_free_upd
AFTER UPDATE ON free_code_state
BEGIN
    UPDATE legacy_meta SET revision = revision + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_legacy_meta_free_del
AFTER DELETE ON free_code_state
BEGIN
    UPDATE legacy_meta SET revision = revision + 1 WHERE id = 1;
END;
"""

# 演示种子数据：A/B/C/D 四个站 + 一个空闲码 F0
SEED_STATIONS = [
    (1, "A001", "东站"),
    (2, "B002", "西站"),
    (3, "C003", "南站"),
    (4, "D004", "北站"),
]
SEED_FREE_CODE = "F000"


def _seed_waybills() -> list[tuple[str, int, str]]:
    rows: list[tuple[str, int, str]] = []
    # 各站运单数：A=3, B=4, C=2, D=1
    counts = {1: 3, 2: 4, 3: 2, 4: 1}
    seq = 1
    for station_id, count in counts.items():
        code = dict((sid, code) for sid, code, _ in SEED_STATIONS)[station_id]
        for _ in range(count):
            rows.append((f"WB{seq:05d}", station_id, code))
            seq += 1
    return rows


# ---------------------------------------------------------------------------
# 进度库 schema
# ---------------------------------------------------------------------------
APP_SCHEMA = """
CREATE TABLE IF NOT EXISTS swap_orders (
    order_no         TEXT PRIMARY KEY,
    status           TEXT NOT NULL CHECK (status IN ('RUNNING', 'COMPLETED', 'REJECTED')),
    target_mapping   TEXT NOT NULL,   -- JSON: {"当前码": "目标码"}
    rewrite_cap      INTEGER NOT NULL,
    planned_total    INTEGER NOT NULL,-- 方案测算的总改写笔数
    actual_rewrites  INTEGER NOT NULL DEFAULT 0,
    plan             TEXT,            -- JSON: 完整步骤列表
    free_code        TEXT,
    crash_after_step TEXT,            -- JSON: 演示用故障注入步号
    reject_reason    TEXT,
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS swap_progress (
    order_no      TEXT PRIMARY KEY,
    steps_applied INTEGER NOT NULL DEFAULT 0,
    step_costs    TEXT NOT NULL DEFAULT '[]',  -- JSON: 已落账每步的实际笔数
    FOREIGN KEY (order_no) REFERENCES swap_orders(order_no)
);
"""


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


@contextmanager
def legacy_conn() -> Iterator[sqlite3.Connection]:
    conn = connect(settings.legacy_db_path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def app_conn() -> Iterator[sqlite3.Connection]:
    conn = connect(settings.app_db_path)
    try:
        yield conn
    finally:
        conn.close()


def init_db(seed: bool = True) -> None:
    """建库建表；``seed=True`` 且旧库为空时写入演示数据。"""
    with legacy_conn() as conn:
        conn.executescript(LEGACY_SCHEMA)
        if seed and conn.execute("SELECT COUNT(*) FROM stations").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO stations(station_id, station_code, station_name) VALUES (?, ?, ?)",
                SEED_STATIONS,
            )
            conn.executemany(
                "INSERT INTO waybills(waybill_no, station_id, station_code) VALUES (?, ?, ?)",
                _seed_waybills(),
            )
            conn.execute(
                "INSERT INTO free_code_state(id, free_code) VALUES (1, ?)",
                (SEED_FREE_CODE,),
            )
    with app_conn() as conn:
        conn.executescript(APP_SCHEMA)


def reset_and_seed() -> None:
    """清空两个库并重新播种（仅用于演示/测试的可重复环境）。"""
    import os

    for path in (settings.legacy_db_path, settings.app_db_path):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(path + suffix)
            except FileNotFoundError:
                pass
    init_db(seed=True)
