"""SQLite 持久化：印版、着墨格、观测、展签结论。"""

import os
import sqlite3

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
"""


def connect(db_path):
    directory = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(db_path):
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
