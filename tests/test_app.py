"""Flask 应用端到端流程测试（使用临时 SQLite 库）。"""

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app


@pytest.fixture()
def client(tmp_path):
    db_path = str(tmp_path / "test.db")
    app = create_app(db_path=db_path)
    app.config["TESTING"] = True
    with app.test_client() as c:
        c.db_path = db_path
        yield c


def q(sql, db_path, args=()):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return rows


def add_block(client, name, color, hexv="#888888"):
    return client.post("/blocks/add",
                       data={"name": name, "color": color, "hex": hexv})


def toggle(client, bid, x, y):
    return client.post(f"/blocks/{bid}/toggle_cell", json={"x": x, "y": y})


def observe(client, x, y, color):
    return client.post("/observe/set", json={"x": x, "y": y, "color": color})


def block_ids(client):
    return [r["id"] for r in q("SELECT id FROM blocks ORDER BY id", client.db_path)]


def test_full_flow_conclusion_collect_withdraw_review(client):
    add_block(client, "版甲", "红", "#cc0000")
    add_block(client, "版乙", "蓝", "#0000cc")
    a, b = block_ids(client)

    # 两块版都印 (0,0)
    assert toggle(client, a, 0, 0).get_json()["ok"]
    assert toggle(client, b, 0, 0).get_json()["ok"]

    # 观测 (0,0)=蓝 -> 乙必晚于甲
    assert observe(client, 0, 0, "蓝").get_json()["ok"]

    # 查询：甲先于乙，结论确定
    html = client.get(f"/query?a={a}&b={b}").get_data(as_text=True)
    assert "都先于" in html and "版甲" in html and "收进展签" in html

    # 收进展签
    client.post("/label/collect", data={"a_id": a, "b_id": b})
    html = client.get("/label").get_data(as_text=True)
    assert "版甲" in html and "先于" in html and "版乙" in html
    entries = q("SELECT * FROM label_entries", client.db_path)
    assert len(entries) == 1 and entries[0]["status"] == "active"

    # 改观测为红 -> 先后反转，原结论失去依据 -> 撤下并标待复核
    assert observe(client, 0, 0, "红").get_json()["ok"]
    entries = q("SELECT * FROM label_entries", client.db_path)
    assert entries[0]["status"] == "pending"
    html = client.get("/label").get_data(as_text=True)
    assert "展签暂无结论" in html
    html = client.get("/blocks").get_data(as_text=True)
    assert "待复核" in html and "相反" in html

    # 复核：当前支持相反先后，维持待复核
    eid = entries[0]["id"]
    client.post(f"/label/{eid}/review")
    assert q("SELECT status FROM label_entries", client.db_path)[0]["status"] == "pending"

    # 观测改回蓝 -> 复核通过，重新收进展签
    assert observe(client, 0, 0, "蓝").get_json()["ok"]
    client.post(f"/label/{eid}/review")
    assert q("SELECT status FROM label_entries", client.db_path)[0]["status"] == "active"
    html = client.get("/label").get_data(as_text=True)
    assert "版甲" in html and "先于" in html


def test_unsat_observation_rolled_back(client):
    add_block(client, "版甲", "红", "#cc0000")
    (a,) = block_ids(client)
    assert toggle(client, a, 0, 0).get_json()["ok"]

    # 观测一个没有任何版能印出的颜色 -> 无解 -> 退回
    res = observe(client, 0, 0, "蓝").get_json()
    assert not res["ok"] and "退回" in res["msg"]
    assert q("SELECT * FROM observations", client.db_path) == []

    # 正常观测不受影响
    assert observe(client, 0, 0, "红").get_json()["ok"]
    assert len(q("SELECT * FROM observations", client.db_path)) == 1


def test_unsat_block_edit_rolled_back(client):
    add_block(client, "版甲", "红", "#cc0000")
    (a,) = block_ids(client)
    assert toggle(client, a, 0, 0).get_json()["ok"]
    assert observe(client, 0, 0, "红").get_json()["ok"]

    # 把唯一的版改成绿色 -> 观测红无解 -> 退回，墨色保持红
    client.post(f"/blocks/{a}/update",
                data={"name": "版甲", "color": "绿", "hex": "#00cc00"})
    row = q("SELECT color FROM blocks", client.db_path)[0]
    assert row["color"] == "红"


def test_undetermined_query_shows_two_orders(client):
    add_block(client, "版甲", "红", "#cc0000")
    add_block(client, "版乙", "蓝", "#0000cc")
    a, b = block_ids(client)
    toggle(client, a, 0, 0)
    toggle(client, b, 1, 1)
    observe(client, 0, 0, "红")
    observe(client, 1, 1, "蓝")

    html = client.get(f"/query?a={a}&b={b}").get_data(as_text=True)
    assert "先后不能确定" in html
    assert "印序甲" in html and "印序乙" in html
    # 两条完整印序都列出两块版
    assert html.count("版甲") >= 2 and html.count("版乙") >= 2


def test_delete_block_withdraws_label_entry(client):
    add_block(client, "版甲", "红", "#cc0000")
    add_block(client, "版乙", "蓝", "#0000cc")
    add_block(client, "版丙", "绿", "#00cc00")
    a, b, c = block_ids(client)
    for bid in (a, b, c):
        toggle(client, bid, 0, 0)
    observe(client, 0, 0, "蓝")   # 乙最晚 -> 甲先于乙、丙先于乙

    client.post("/label/collect", data={"a_id": a, "b_id": b})
    assert q("SELECT status FROM label_entries", client.db_path)[0]["status"] == "active"

    # 删除版甲：观测仍可满足（乙盖丙），删除生效；结论因版已删除而撤下
    client.post(f"/blocks/{a}/delete")
    assert len(q("SELECT * FROM blocks", client.db_path)) == 2
    entry = q("SELECT * FROM label_entries", client.db_path)[0]
    assert entry["status"] == "pending" and "删除" in entry["reason"]


def test_collect_only_when_forced(client):
    add_block(client, "版甲", "红", "#cc0000")
    add_block(client, "版乙", "蓝", "#0000cc")
    a, b = block_ids(client)
    toggle(client, a, 0, 0)
    toggle(client, b, 1, 1)
    # 无观测 -> 先后不能确定 -> 收录请求被拒绝
    client.post("/label/collect", data={"a_id": a, "b_id": b})
    assert q("SELECT * FROM label_entries", client.db_path) == []


def test_collect_idempotent(client):
    add_block(client, "版甲", "红", "#cc0000")
    add_block(client, "版乙", "蓝", "#0000cc")
    a, b = block_ids(client)
    toggle(client, a, 0, 0)
    toggle(client, b, 0, 0)
    observe(client, 0, 0, "蓝")
    client.post("/label/collect", data={"a_id": a, "b_id": b})
    client.post("/label/collect", data={"a_id": a, "b_id": b})
    assert len(q("SELECT * FROM label_entries", client.db_path)) == 1


def test_block_limit_12(client):
    for i in range(12):
        add_block(client, f"版{i + 1}", "墨")
    assert len(q("SELECT * FROM blocks", client.db_path)) == 12
    add_block(client, "版13", "墨")
    assert len(q("SELECT * FROM blocks", client.db_path)) == 12


def test_observe_change_color_and_erase(client):
    add_block(client, "版甲", "红", "#cc0000")
    add_block(client, "版乙", "蓝", "#0000cc")
    a, b = block_ids(client)
    toggle(client, a, 2, 3)
    toggle(client, b, 2, 3)
    assert observe(client, 2, 3, "红").get_json()["ok"]
    # 改色
    assert observe(client, 2, 3, "蓝").get_json()["ok"]
    rows = q("SELECT color FROM observations WHERE x=2 AND y=3", client.db_path)
    assert rows[0]["color"] == "蓝"
    # 擦除
    assert client.post("/observe/erase", json={"x": 2, "y": 3}).get_json()["ok"]
    assert q("SELECT * FROM observations", client.db_path) == []


def test_pages_render(client):
    for path in ("/blocks", "/observe", "/query", "/label"):
        assert client.get(path).status_code == 200
