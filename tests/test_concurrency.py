"""并发与交错场景回归测试。

覆盖任务要求的三类自测：
1. 两个（多个）窗口同时收录同一先后 -> label_entries 只存一条；
   若已有 pending 记录，并发收录恢复的是原条目（同一 id）。
2. 复核入库前条目已被移除 -> 页面提示“已移除”，不再 404；
   复核与移除并发时不出现 500，最终状态一致。
3. 印序核对（analyze_pair）进行期间，其他窗口仍能保存观测。

另含：资料版本令牌过期后收录给出“资料有变请重试”提示；
旧版 SQLite 卷（无唯一索引/版本表、含重复条目）可幂等迁移。
"""

import re
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import logic  # noqa: E402
from app import create_app  # noqa: E402


@pytest.fixture()
def app(tmp_path):
    application = create_app(db_path=str(tmp_path / "conc.db"))
    application.config["TESTING"] = True
    application.db_path = str(tmp_path / "conc.db")
    return application


@pytest.fixture()
def client(app):
    with app.test_client() as c:
        yield c


def q(app, sql, args=()):
    conn = sqlite3.connect(app.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def block_ids(app):
    return [r[0] for r in q(app, "SELECT id FROM blocks ORDER BY id")]


def setup_forced_ab(client, app, obs_color="蓝"):
    """甲=红、乙=蓝，两版都印 (0,0)；观测色决定强制先后。

    obs=蓝 -> 乙最晚 -> 甲先于乙（提交 (a=甲,b=乙) 为 a_first）。
    obs=红 -> 甲最晚 -> 乙先于甲。
    """
    r1 = client.post("/blocks/add",
                     data={"name": "版甲", "color": "红", "hex": "#cc0000"})
    assert r1.status_code == 302
    r2 = client.post("/blocks/add",
                     data={"name": "版乙", "color": "蓝", "hex": "#0000cc"})
    assert r2.status_code == 302
    a, b = block_ids(app)
    assert client.post(f"/blocks/{a}/toggle_cell",
                       json={"x": 0, "y": 0}).get_json()["ok"]
    assert client.post(f"/blocks/{b}/toggle_cell",
                       json={"x": 0, "y": 0}).get_json()["ok"]
    assert client.post("/observe/set",
                       json={"x": 0, "y": 0, "color": obs_color}
                       ).get_json()["ok"]
    return a, b


def state_rev(app):
    return q(app, "SELECT value FROM app_meta WHERE key='state_rev'")[0][0]


# ---------- 同时收录同一先后只存一条 ----------

def test_concurrent_collect_same_pair_single_row(app, client):
    a, b = setup_forced_ab(client, app, "蓝")
    n = 10
    barrier = threading.Barrier(n)
    statuses = []
    status_lock = threading.Lock()

    def worker():
        c = app.test_client()
        barrier.wait()
        r = c.post("/label/collect", data={"a_id": a, "b_id": b})
        with status_lock:
            statuses.append(r.status_code)

    with ThreadPoolExecutor(max_workers=n) as pool:
        list(pool.map(lambda _: worker(), range(n)))

    assert statuses == [302] * n
    rows = q(app, "SELECT * FROM label_entries")
    assert len(rows) == 1
    assert rows[0]["a_id"] == a and rows[0]["b_id"] == b
    assert rows[0]["status"] == "active"


def test_concurrent_collect_restores_pending_original_row(app, client):
    a, b = setup_forced_ab(client, app, "蓝")
    client.post("/label/collect", data={"a_id": a, "b_id": b})
    original_eid = q(app, "SELECT id FROM label_entries")[0][0]

    # 观测反转 -> 原结论失去依据，自动撤下为 pending
    assert client.post("/observe/set",
                       json={"x": 0, "y": 0, "color": "红"}).get_json()["ok"]
    assert q(app, "SELECT status FROM label_entries")[0][0] == "pending"

    # 资料恢复支持原先后；pending 条目仍在，等待复核或重新收录
    assert client.post("/observe/set",
                       json={"x": 0, "y": 0, "color": "蓝"}).get_json()["ok"]
    assert q(app, "SELECT status FROM label_entries")[0][0] == "pending"

    n = 8
    barrier = threading.Barrier(n)
    responses = []

    def worker():
        c = app.test_client()
        barrier.wait()
        r = c.post("/label/collect",
                   data={"a_id": a, "b_id": b,
                         "state_rev": int(state_rev(app))})
        responses.append(r.status_code)

    with ThreadPoolExecutor(max_workers=n) as pool:
        list(pool.map(lambda _: worker(), range(n)))

    assert responses == [302] * n
    rows = q(app, "SELECT id, status FROM label_entries")
    assert len(rows) == 1
    # 恢复的是原来那条 pending 记录，而不是新插入的第二条
    assert rows[0]["id"] == original_eid
    assert rows[0]["status"] == "active"


# ---------- 资料有变：旧判定令牌收录被拒并提示重试 ----------

def test_collect_with_stale_rev_after_material_change_prompts_retry(app, client):
    a, b = setup_forced_ab(client, app, "蓝")
    html = client.get(f"/query?a={a}&b={b}").get_data(as_text=True)
    m = re.search(r'name="state_rev"\s+value="(\d+)"', html)
    assert m, "查询页收录表单应携带 state_rev 令牌"
    stale_rev = m.group(1)
    assert "都先于" in html

    # 另一窗口在判定之后、入库之前改了观测（结论反转为乙先于甲）
    assert client.post("/observe/set",
                       json={"x": 0, "y": 0, "color": "红"}).get_json()["ok"]
    assert state_rev(app) != stale_rev

    resp = client.post("/label/collect",
                       data={"a_id": a, "b_id": b,
                             "state_rev": stale_rev},
                       follow_redirects=True)
    body = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "重试" in body and ("改动" in body or "变动" in body)
    # 没有任何条目被挂出
    assert q(app, "SELECT COUNT(*) AS c FROM label_entries")[0]["c"] == 0

    # 刷新后的查询页展示入库时资料对应的新结论（相反方向）
    fresh = client.get(f"/query?a={a}&b={b}").get_data(as_text=True)
    assert "版乙" in fresh and "都先于" in fresh


# ---------- 复核时条目已被移除 ----------

def test_review_unknown_entry_prompts_removed_instead_of_404(app, client):
    setup_forced_ab(client, app)
    resp = client.post("/label/999999/review", follow_redirects=True)
    assert resp.status_code == 200
    assert "已被其他窗口移除" in resp.get_data(as_text=True)


def test_review_after_dismiss_prompts_removed(app, client):
    a, b = setup_forced_ab(client, app, "蓝")
    client.post("/label/collect", data={"a_id": a, "b_id": b})
    eid = q(app, "SELECT id FROM label_entries")[0][0]
    client.post("/observe/set",
                json={"x": 0, "y": 0, "color": "红"})  # -> pending
    client.post(f"/label/{eid}/dismiss")
    assert q(app, "SELECT COUNT(*) AS c FROM label_entries")[0]["c"] == 0

    resp = client.post(f"/label/{eid}/review", follow_redirects=True)
    assert resp.status_code == 200
    assert "移除" in resp.get_data(as_text=True)


def test_concurrent_review_and_dismiss_race_is_consistent(app, client):
    a, b = setup_forced_ab(client, app, "蓝")
    client.post("/label/collect", data={"a_id": a, "b_id": b})
    eid = q(app, "SELECT id FROM label_entries")[0][0]
    client.post("/observe/set",
                json={"x": 0, "y": 0, "color": "红"})   # 撤下 -> pending
    client.post("/observe/set",
                json={"x": 0, "y": 0, "color": "蓝"})   # 资料恢复支持原结论

    n_reviewers = 6
    n_workers = n_reviewers + 1  # 6 个复核 + 1 个移除
    barrier = threading.Barrier(n_workers)
    errors = []
    review_bodies = []
    body_lock = threading.Lock()

    def review_worker():
        c = app.test_client()
        barrier.wait()
        try:
            r = c.post(f"/label/{eid}/review", follow_redirects=True)
            if r.status_code != 200:
                errors.append(("review-status", r.status_code))
            with body_lock:
                review_bodies.append(r.get_data(as_text=True))
        except Exception as exc:  # 任何未处理异常都算失败
            errors.append(("review-exc", repr(exc)))

    def dismiss_worker():
        c = app.test_client()
        barrier.wait()
        try:
            r = c.post(f"/label/{eid}/dismiss")
            if r.status_code != 302:
                errors.append(("dismiss-status", r.status_code))
        except Exception as exc:
            errors.append(("dismiss-exc", repr(exc)))

    threads = [threading.Thread(target=review_worker)
               for _ in range(n_reviewers)]
    threads.append(threading.Thread(target=dismiss_worker))
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
        assert not t.is_alive(), "并发线程超时未结束"

    assert errors == []
    # 每条复核响应都必须是“恢复成功”或“已移除”二者之一，不得 500/404
    for body in review_bodies:
        assert ("复核通过" in body) or ("已被其他窗口移除" in body)
    rows = q(app, "SELECT id, status FROM label_entries")
    assert len(rows) <= 1
    if rows:
        assert rows[0]["id"] == eid and rows[0]["status"] == "active"


# ---------- 核对期间其他窗口仍能保存观测 ----------

def test_observe_save_proceeds_while_analysis_in_progress(app, client,
                                                         monkeypatch):
    a, b = setup_forced_ab(client, app, "蓝")
    started = threading.Event()
    release = threading.Event()
    original_analyze = logic.analyze_pair

    def slow_analyze(blocks, observations, ia, ib):
        started.set()
        assert release.wait(timeout=10), "慢分析未被放行"
        return original_analyze(blocks, observations, ia, ib)

    monkeypatch.setattr(logic, "analyze_pair", slow_analyze)

    query_client = app.test_client()
    query_result = {}

    def query_worker():
        query_result["response"] = query_client.get(
            f"/query?a={a}&b={b}")

    worker = threading.Thread(target=query_worker)
    worker.start()
    assert started.wait(timeout=5), "核对未进入分析阶段"

    # 核对线程正卡在分析中；另一窗口此时保存观测必须很快成功
    t0 = time.monotonic()
    save = client.post("/observe/set",
                       json={"x": 0, "y": 0, "color": "红"})
    elapsed = time.monotonic() - t0
    assert save.get_json()["ok"] is True
    assert elapsed < 3.0, f"核对期间观测保存被阻塞 {elapsed:.2f}s"

    release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert query_result["response"].status_code == 200
    assert "都先于" in query_result["response"].get_data(as_text=True)


# ---------- 交错压力：收录与观测保存并发，终态恒一致 ----------

def test_interleaved_collect_and_observation_saves_keep_invariants(app, client):
    a, b = setup_forced_ab(client, app, "蓝")
    client.post("/label/collect", data={"a_id": a, "b_id": b})

    def flip(i):
        c = app.test_client()
        color = "红" if i % 2 else "蓝"
        r = c.post("/observe/set", json={"x": 0, "y": 0, "color": color})
        return r.get_json()["ok"]

    def collect(_i):
        c = app.test_client()
        r = c.post("/label/collect", data={"a_id": a, "b_id": b})
        return r.status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(flip, i) for i in range(24)]
        futs += [pool.submit(collect, i) for i in range(12)]
        outcomes = [f.result(timeout=60) for f in futs]

    assert all(outcomes[:24]), "存在观测保存失败（可能是锁竞争）"
    assert all(code == 302 for code in outcomes[24:]), outcomes[24:]

    rows = q(app, "SELECT id, a_id, b_id, status FROM label_entries")
    pairs = [(r["a_id"], r["b_id"]) for r in rows]
    assert len(pairs) == len(set(pairs)), "同一有向先后出现多条记录"

    block_rows = q(app, "SELECT id, name, color, hex FROM blocks ORDER BY id")
    blocks = [{"id": r["id"], "name": r["name"], "color": r["color"],
               "cells": set()} for r in block_rows]
    idx = {b["id"]: i for i, b in enumerate(blocks)}
    for cr in q(app, "SELECT block_id, x, y FROM block_cells"):
        blocks[idx[cr["block_id"]]]["cells"].add((cr["x"], cr["y"]))
    obs = {(r["x"], r["y"]): r["color"]
           for r in q(app, "SELECT x, y, color FROM observations")}

    # 每条仍在展签上的结论，在最终入库资料下都必须确实确定同一先后
    for r in rows:
        if r["status"] == "active":
            res = logic.analyze_pair(blocks, obs, idx[r["a_id"]],
                                     idx[r["b_id"]])
            assert res["status"] == "a_first", (r["id"], res["status"])


# ---------- 旧 SQLite 卷迁移 ----------

def test_legacy_volume_migration_dedups_and_creates_unique_index(tmp_path):
    db_path = str(tmp_path / "legacy-printshop.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE blocks (
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
          color TEXT NOT NULL, hex TEXT NOT NULL DEFAULT '#888888');
        CREATE TABLE block_cells (
          block_id INTEGER NOT NULL, x INTEGER NOT NULL, y INTEGER NOT NULL,
          PRIMARY KEY (block_id, x, y));
        CREATE TABLE observations (
          x INTEGER NOT NULL, y INTEGER NOT NULL, color TEXT NOT NULL,
          PRIMARY KEY (x, y));
        CREATE TABLE label_entries (
          id INTEGER PRIMARY KEY AUTOINCREMENT, a_id INTEGER, b_id INTEGER,
          a_name TEXT NOT NULL, b_name TEXT NOT NULL,
          a_color TEXT NOT NULL, b_color TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'active', reason TEXT,
          created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
          updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')));
        INSERT INTO blocks (name, color) VALUES ('版甲','红'), ('版乙','蓝');
        INSERT INTO label_entries
          (a_id,b_id,a_name,b_name,a_color,b_color,status) VALUES
          (1,2,'版甲','版乙','红','蓝','active'),
          (1,2,'版甲','版乙','红','蓝','active'),
          (1,2,'版甲','版乙','红','蓝','pending');
        """)
    conn.commit()
    conn.close()

    create_app(db_path=db_path)  # 触发 init_db 幂等迁移

    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id, status FROM label_entries ORDER BY id").fetchall()
        assert len(rows) == 1
        assert rows[0] == (1, "active")  # 保留最早的有效原条目
        indexes = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")]
        assert "idx_label_pair" in indexes
        rev = conn.execute(
            "SELECT value FROM app_meta WHERE key='state_rev'").fetchone()
        assert rev == ("0",)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO label_entries (a_id,b_id,a_name,b_name,"
                "a_color,b_color) VALUES (1,2,'x','y','红','蓝')")
            conn.commit()
    finally:
        conn.close()
