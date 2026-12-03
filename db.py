"""SQLite 持久化：印版、着墨格、观测、展签结论、资料版本号。

并发约定：
- 所有印版/观测改动都经 app.finalize_change 在同一事务内落库并复核展签，
  成功时把 app_meta.state_rev 加一；页面用该版本号判断“判定后资料是否变过”。
- label_entries 对有向先后 (a_id, b_id) 建唯一索引：同一先后只允许一条，
  并发收录由唯一索引 + BEGIN IMMEDIATE 串行化保证不产生重复。
- 沿用既有 SQLite 卷（默认 ./data/printshop.db，PRINTSHOP_DB 可覆盖）；
  init_db 对旧库做幂等迁移（合并历史重复条目后再建唯一索引）。
"""

import os
import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS blocks (
  id     INTEGER PRIMARY KEY AUTOINCREMENT,
  name   TEXT NOT NULL,
  color  TEXT NOT NULL,
  hex    TEXT NOT NULL DEFAULT '#888888'
);
CREATE TABLE IF NOT EXISTS block_cells (
  block_id INTEGER NOT NULL REFERENCES blocks(id) ON DELETE CASCADE,
  x INTEGER NOT NULL CHECK (x BETWEEN 0 AND 31),
  y INTEGER NOT NULL CHECK (y BETWEEN 0 AND 31),
  PRIMARY KEY (block_id, x, y)
);
CREATE TABLE IF NOT EXISTS observations (
  x INTEGER NOT NULL CHECK (x BETWEEN 0 AND 31),
  y INTEGER NOT NULL CHECK (y BETWEEN 0 AND 31),
  color TEXT NOT NULL,
  PRIMARY KEY (x, y)
);
-- 展签结论：a 先于 b 印刷。status: active=在展签上, pending=待复核（已撤下）
CREATE TABLE IF NOT EXISTS label_entries (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  a_id    INTEGER,
  b_id    INTEGER,
  a_name  TEXT NOT NULL,
  b_name  TEXT NOT NULL,
  a_color TEXT NOT NULL,
  b_color TEXT NOT NULL,
  status  TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'pending')),
  reason  TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
-- 资料版本：印版/观测每发生一次生效改动，state_rev 原子加一。
CREATE TABLE IF NOT EXISTS app_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

# 同一有向先后（a 先于 b）至多一条；NULL 版 id 不参与（实际写入总有 id）。
PAIR_INDEX_SQL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_label_pair "
    "ON label_entries(a_id, b_id)"
)

STATE_REV_KEY = "state_rev"


def connect(db_path):
    directory = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # 并发写竞争时等待锁而不是立刻报错；核对（CPU 推理）在写事务外进行，
    # 临界区只含短读写，5s 足够覆盖馆内单机的交错操作。
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def get_state_rev(conn):
    """当前印版/观测资料版本号（旧库迁移后初始为 0）。"""
    row = conn.execute("SELECT value FROM app_meta WHERE key=?",
                       (STATE_REV_KEY,)).fetchone()
    if row is None:
        return 0
    try:
        return int(row["value"])
    except (TypeError, ValueError):
        return 0


def bump_state_rev(conn):
    """在调用方的改动事务内把资料版本加一（与改动同提交/同回滚）。"""
    conn.execute(
        "INSERT INTO app_meta(key, value) VALUES(?, '1') "
        "ON CONFLICT(key) DO UPDATE SET "
        "value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)",
        (STATE_REV_KEY,))


@contextmanager
def immediate_tx(conn):
    """开启 BEGIN IMMEDIATE 写事务：立即取得保留锁，串行化“判定+入库”。

    正常退出且事务仍在时提交；异常或调用方已回滚时不重复处理。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    else:
        if conn.in_transaction:
            conn.commit()


def _migrate_label_pairs(conn):
    """合并旧版本并发收录可能产生的同方向重复条目，再建唯一索引。

    每个 (a_id, b_id) 只保留一条：优先保留 active 条目；同为一种状态时
    保留最早 id（即最初收录/恢复的原条目），与“有待复核记录就恢复原条目”
    的语义一致。
    """
    rows = conn.execute(
        "SELECT id, a_id, b_id, status FROM label_entries "
        "WHERE a_id IS NOT NULL AND b_id IS NOT NULL ORDER BY id"
    ).fetchall()
    survivor = {}  # pair -> 保留行 id
    for r in rows:
        key = (r["a_id"], r["b_id"])
        keep = survivor.get(key)
        if keep is None:
            survivor[key] = r["id"]
            continue
        keep_status = conn.execute(
            "SELECT status FROM label_entries WHERE id=?", (keep,)
        ).fetchone()["status"]
        if keep_status != "active" and r["status"] == "active":
            # 旧的是待复核、新的是有效条目：删掉旧的，保留有效那条
            conn.execute("DELETE FROM label_entries WHERE id=?", (keep,))
            survivor[key] = r["id"]
        else:
            conn.execute("DELETE FROM label_entries WHERE id=?", (r["id"],))
    conn.execute(PAIR_INDEX_SQL)


def init_db(db_path):
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO app_meta(key, value) VALUES(?, '0')",
            (STATE_REV_KEY,))
        _migrate_label_pairs(conn)
        conn.commit()
    finally:
        conn.close()
