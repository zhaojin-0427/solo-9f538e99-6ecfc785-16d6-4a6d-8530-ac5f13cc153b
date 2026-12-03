"""套色版画印序管理网页（Flask）。

页面：
- /blocks   印版编辑页：录入/修改/删除印版、点选着墨格；展签待复核列表也在此页。
- /observe  成品观测页：在 32x32 成品格图上点记、改色、擦除观测。
- /query    印序查询页：选两块版，给出确定结论或两条相反的相符印序。
- /label    展签页：当前有效的印序结论。

规则：
- 任何改动提交前校验：若导致没有任何印序符合观测，则回滚本次改动，
  原观测与展签照用。
- 改动生效后复核展签：失去依据的结论自动撤下，在编辑页标为待复核。
"""

import os
import sqlite3

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template,
                   request, url_for)

import db as dbmod
import logic

GRID = 32
MAX_BLOCKS = 12
DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "data", "printshop.db")

# 资料在判定后发生变动、入库时已不能确定先后时的统一提示
RETRY_HINT = "印版或观测资料在判定之后有改动，入库时的资料已不能确定该先后，" \
             "本次未生效。请刷新查询页（或待复核列表）核对后重试。"
REMOVED_HINT = "该条目在复核入库前已被其他窗口移除，本次复核未生效。"
LOCK_HINT = "当前有其他窗口正在保存资料，数据库暂时忙碌，本次操作未生效，请稍后重试。"


def create_app(db_path=None):
    app = Flask(__name__)
    app.config["DB_PATH"] = db_path or os.environ.get("PRINTSHOP_DB", DEFAULT_DB)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "printshop-dev-secret")
    dbmod.init_db(app.config["DB_PATH"])

    def get_db():
        if "db" not in g:
            g.db = dbmod.connect(app.config["DB_PATH"])
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    # ---------------- 数据装载 ----------------

    def load_blocks(conn):
        rows = conn.execute("SELECT * FROM blocks ORDER BY id").fetchall()
        blocks = [dict(r, cells=set()) for r in rows]
        by_id = {b["id"]: b for b in blocks}
        for r in conn.execute("SELECT block_id, x, y FROM block_cells"):
            by_id[r["block_id"]]["cells"].add((r["x"], r["y"]))
        return blocks

    def load_obs(conn):
        return {(r["x"], r["y"]): r["color"]
                for r in conn.execute("SELECT x, y, color FROM observations")}

    def palette_of(blocks):
        """墨色 -> 展示色（取第一块同色的版）。"""
        pal = {}
        for b in blocks:
            pal.setdefault(b["color"], b["hex"])
        return pal

    # ---------------- 改动校验与展签复核 ----------------

    def revalidate_labels(conn, blocks, obs):
        """改动生效前复核展签：失去依据的结论撤下并标为待复核。"""
        idx = {b["id"]: i for i, b in enumerate(blocks)}
        entries = conn.execute(
            "SELECT * FROM label_entries WHERE status='active'").fetchall()
        for e in entries:
            if e["a_id"] not in idx or e["b_id"] not in idx:
                conn.execute(
                    "UPDATE label_entries SET status='pending', reason=?, "
                    "updated_at=datetime('now','localtime') WHERE id=?",
                    ("相关印版已被删除，结论失去依据", e["id"]))
                continue
            res = logic.analyze_pair(blocks, obs, idx[e["a_id"]], idx[e["b_id"]])
            if res["status"] == "a_first":
                # 结论仍成立，刷新版名/墨色快照
                a, b = blocks[idx[e["a_id"]]], blocks[idx[e["b_id"]]]
                conn.execute(
                    "UPDATE label_entries SET a_name=?, b_name=?, a_color=?, "
                    "b_color=?, updated_at=datetime('now','localtime') WHERE id=?",
                    (a["name"], b["name"], a["color"], b["color"], e["id"]))
            else:
                reason = {
                    "undetermined": "改动后两块版的先后已不能确定",
                    "b_first": "改动后相符印序支持相反的先后",
                    "unsat": "当前观测下不存在相符印序",
                    "timeout": "印序校验超时",
                }.get(res["status"], "结论失去依据")
                conn.execute(
                    "UPDATE label_entries SET status='pending', reason=?, "
                    "updated_at=datetime('now','localtime') WHERE id=?",
                    (reason, e["id"]))

    def finalize_change(conn):
        """改动提交前校验。返回 (ok, msg)；无解或超时则回滚。

        校验、展签复核、资料版本号递增与本次改动在同一事务内提交，
        保证“资料改动”和“失去依据的结论转待复核”同时生效。
        """
        blocks, obs = load_blocks(conn), load_obs(conn)
        try:
            solvable = logic.has_solution(blocks, obs)
            if solvable:
                revalidate_labels(conn, blocks, obs)
                dbmod.bump_state_rev(conn)
        except logic.SearchBudgetExceeded:
            conn.rollback()
            return False, "印序校验超时，本次改动已退回，原观测与展签照用。"
        if not solvable:
            conn.rollback()
            return False, "本次改动会导致没有任何印序符合观测，已退回，原观测与展签照用。"
        conn.commit()
        return True, None

    def analyze_pair_safe(blocks, obs, idx, a_id, b_id):
        """包装 analyze_pair，把超时统一成可提示的结果（不抛异常出路由）。"""
        try:
            return logic.analyze_pair(blocks, obs, idx[a_id], idx[b_id])
        except logic.SearchBudgetExceeded:
            return {"status": "timeout"}

    def failure_flash_for(res, form_rev, cur_rev):
        """收录/复核未通过时的提示；资料版本变过则明确提示重试。"""
        changed = form_rev is not None and form_rev != cur_rev
        base = {
            "undetermined": "当前观测下两块版的先后仍不能确定。",
            "b_first": "当前相符印序支持相反的先后。",
            "unsat": "当前观测下不存在相符印序。",
            "timeout": "印序校验超时，请简化资料后重试。",
        }.get(res["status"], "当前资料不能确定该先后。")
        if changed and res["status"] != "timeout":
            return RETRY_HINT + base
        return base + ("请刷新页面核对后重试。" if res["status"] != "timeout"
                       else "")

    def store_label_entry(conn, a_id, b_id, a, b):
        """在已开启的写事务内，按有向先后 (a_id,b_id) 唯一落库。

        同一先后只存一条：已有记录（无论 active/pending）一律复用——
        pending 记录恢复原条目为 active；active 仅刷新版名/墨色快照。
        返回 (row, action)，action 为 created/restored/exists。
        """
        row = conn.execute(
            "SELECT * FROM label_entries WHERE a_id=? AND b_id=?",
            (a_id, b_id)).fetchone()
        if row is None:
            try:
                cur = conn.execute(
                    "INSERT INTO label_entries (a_id, b_id, a_name, b_name, "
                    "a_color, b_color) VALUES (?,?,?,?,?,?)",
                    (a_id, b_id, a["name"], b["name"],
                     a["color"], b["color"]))
            except sqlite3.IntegrityError:
                # 并发窗口已抢先插入同一先后（唯一索引兜底）：改为复用那条
                row = conn.execute(
                    "SELECT * FROM label_entries WHERE a_id=? AND b_id=?",
                    (a_id, b_id)).fetchone()
                if row is None:
                    raise
            else:
                row = conn.execute(
                    "SELECT * FROM label_entries WHERE id=?",
                    (cur.lastrowid,)).fetchone()
                return row, "created"
        if row["status"] == "active":
            conn.execute(
                "UPDATE label_entries SET a_name=?, b_name=?, a_color=?, "
                "b_color=?, updated_at=datetime('now','localtime') WHERE id=?",
                (a["name"], b["name"], a["color"], b["color"], row["id"]))
            return row, "exists"
        conn.execute(
            "UPDATE label_entries SET status='active', reason=NULL, "
            "a_name=?, b_name=?, a_color=?, b_color=?, "
            "updated_at=datetime('now','localtime') WHERE id=?",
            (a["name"], b["name"], a["color"], b["color"], row["id"]))
        return conn.execute(
            "SELECT * FROM label_entries WHERE id=?", (row["id"],)).fetchone(), \
            "restored"

    def valid_xy(x, y):
        return isinstance(x, int) and isinstance(y, int) \
            and 0 <= x < GRID and 0 <= y < GRID

    # ---------------- 页面 ----------------

    @app.route("/")
    def index():
        return redirect(url_for("blocks_page"))

    @app.route("/blocks")
    def blocks_page():
        conn = get_db()
        blocks = load_blocks(conn)
        obs = load_obs(conn)
        pal = palette_of(blocks)
        selected = request.args.get("selected", type=int)
        ids = {b["id"] for b in blocks}
        if selected not in ids:
            selected = blocks[0]["id"] if blocks else None
        sel = next((b for b in blocks if b["id"] == selected), None)
        owners = {}
        for b in blocks:
            for cell in b["cells"]:
                owners.setdefault(cell, []).append(b["name"])
        cells = []
        for y in range(GRID):
            for x in range(GRID):
                cell = (x, y)
                if sel and cell in sel["cells"]:
                    bg, cls = sel["hex"], "cell inked"
                elif cell in owners:
                    bg, cls = "#e3e3e3", "cell"
                else:
                    bg, cls = "#ffffff", "cell"
                style = "background:" + bg
                title = "、".join(owners.get(cell, []))
                if cell in obs:
                    cls += " has-obs"
                    style += ";--obs:" + pal.get(obs[cell], "#000000")
                    title += ("｜观测：" if title else "观测：") + obs[cell]
                cells.append({"x": x, "y": y, "cls": cls, "style": style,
                              "title": title, "other": 1 if cell in owners else 0})
        pending = [dict(r) for r in conn.execute(
            "SELECT * FROM label_entries WHERE status='pending' "
            "ORDER BY updated_at DESC")]
        return render_template("blocks.html", blocks=blocks, sel=sel,
                               cells=cells, pending=pending, obs_count=len(obs),
                               max_blocks=MAX_BLOCKS, g32=range(GRID),
                               state_rev=dbmod.get_state_rev(conn))

    @app.route("/blocks/add", methods=["POST"])
    def add_block():
        conn = get_db()
        count = conn.execute("SELECT COUNT(*) c FROM blocks").fetchone()["c"]
        if count >= MAX_BLOCKS:
            flash("至多录入 %d 块印版。" % MAX_BLOCKS)
            return redirect(url_for("blocks_page"))
        name = (request.form.get("name") or "").strip() or "版%d" % (count + 1)
        color = (request.form.get("color") or "").strip()
        hexv = (request.form.get("hex") or "#888888").strip()
        if not color:
            flash("请填写墨色。")
            return redirect(url_for("blocks_page"))
        cur = conn.execute(
            "INSERT INTO blocks (name, color, hex) VALUES (?,?,?)",
            (name[:40], color[:40], hexv[:20]))
        ok, msg = finalize_change(conn)
        flash(msg) if not ok else None
        return redirect(url_for("blocks_page", selected=cur.lastrowid))

    @app.route("/blocks/<int:bid>/update", methods=["POST"])
    def update_block(bid):
        conn = get_db()
        if not conn.execute("SELECT 1 FROM blocks WHERE id=?", (bid,)).fetchone():
            abort(404)
        name = (request.form.get("name") or "").strip()
        color = (request.form.get("color") or "").strip()
        hexv = (request.form.get("hex") or "#888888").strip()
        if not name or not color:
            flash("版名与墨色均不能为空。")
            return redirect(url_for("blocks_page", selected=bid))
        conn.execute("UPDATE blocks SET name=?, color=?, hex=? WHERE id=?",
                     (name[:40], color[:40], hexv[:20], bid))
        ok, msg = finalize_change(conn)
        flash(msg if not ok else "已保存。")
        return redirect(url_for("blocks_page", selected=bid))

    @app.route("/blocks/<int:bid>/delete", methods=["POST"])
    def delete_block(bid):
        conn = get_db()
        conn.execute("DELETE FROM blocks WHERE id=?", (bid,))
        ok, msg = finalize_change(conn)
        flash(msg if not ok else "已删除该印版。")
        return redirect(url_for("blocks_page"))

    @app.route("/blocks/<int:bid>/toggle_cell", methods=["POST"])
    def toggle_cell(bid):
        conn = get_db()
        data = request.get_json(silent=True) or {}
        x, y = data.get("x"), data.get("y")
        if not valid_xy(x, y):
            return jsonify(ok=False, msg="格子坐标无效。")
        if not conn.execute("SELECT 1 FROM blocks WHERE id=?", (bid,)).fetchone():
            return jsonify(ok=False, msg="印版不存在。")
        exists = conn.execute(
            "SELECT 1 FROM block_cells WHERE block_id=? AND x=? AND y=?",
            (bid, x, y)).fetchone()
        if exists:
            conn.execute(
                "DELETE FROM block_cells WHERE block_id=? AND x=? AND y=?",
                (bid, x, y))
            inked = False
        else:
            conn.execute(
                "INSERT INTO block_cells (block_id, x, y) VALUES (?,?,?)",
                (bid, x, y))
            inked = True
        ok, msg = finalize_change(conn)
        if not ok:
            return jsonify(ok=False, msg=msg)
        return jsonify(ok=True, inked=inked)

    @app.route("/observe")
    def observe_page():
        conn = get_db()
        blocks = load_blocks(conn)
        obs = load_obs(conn)
        pal = palette_of(blocks)
        owners = {}
        for b in blocks:
            for cell in b["cells"]:
                owners.setdefault(cell, []).append(b["name"])
        cells = []
        for y in range(GRID):
            for x in range(GRID):
                cell = (x, y)
                title = "、".join(owners.get(cell, []))
                if cell in obs:
                    bg, cls = pal.get(obs[cell], "#000000"), "cell obs"
                    title += ("｜观测：" if title else "观测：") + obs[cell]
                elif cell in owners:
                    bg, cls = "#f0f0f0", "cell"
                else:
                    bg, cls = "#ffffff", "cell"
                cells.append({"x": x, "y": y, "cls": cls,
                              "style": "background:" + bg, "title": title,
                              "any": 1 if cell in owners else 0})
        return render_template("observe.html", cells=cells, palette=pal,
                               obs_count=len(obs), g32=range(GRID))

    @app.route("/observe/set", methods=["POST"])
    def observe_set():
        conn = get_db()
        data = request.get_json(silent=True) or {}
        x, y, color = data.get("x"), data.get("y"), (data.get("color") or "").strip()
        if not valid_xy(x, y) or not color:
            return jsonify(ok=False, msg="观测无效。")
        conn.execute(
            "INSERT INTO observations (x, y, color) VALUES (?,?,?) "
            "ON CONFLICT(x, y) DO UPDATE SET color=excluded.color",
            (x, y, color[:40]))
        ok, msg = finalize_change(conn)
        if not ok:
            return jsonify(ok=False, msg=msg)
        return jsonify(ok=True)

    @app.route("/observe/erase", methods=["POST"])
    def observe_erase():
        conn = get_db()
        data = request.get_json(silent=True) or {}
        x, y = data.get("x"), data.get("y")
        if not valid_xy(x, y):
            return jsonify(ok=False, msg="格子坐标无效。")
        conn.execute("DELETE FROM observations WHERE x=? AND y=?", (x, y))
        ok, msg = finalize_change(conn)
        if not ok:
            return jsonify(ok=False, msg=msg)
        return jsonify(ok=True)

    @app.route("/query")
    def query_page():
        conn = get_db()
        blocks = load_blocks(conn)
        obs = load_obs(conn)
        a_id = request.args.get("a", type=int)
        b_id = request.args.get("b", type=int)
        idx = {b["id"]: i for i, b in enumerate(blocks)}
        result = None
        if a_id is not None and b_id is not None:
            if a_id == b_id:
                result = {"status": "same"}
            elif a_id not in idx or b_id not in idx:
                result = {"status": "missing"}
            else:
                res = logic.analyze_pair(blocks, obs, idx[a_id], idx[b_id])
                result = dict(res)
                for key in ("order", "order_ab", "order_ba"):
                    if key in result:
                        result[key] = [blocks[i] for i in result[key]]
                result["a"] = blocks[idx[a_id]]
                result["b"] = blocks[idx[b_id]]
        return render_template("query.html", blocks=blocks, result=result,
                               a_id=a_id, b_id=b_id,
                               state_rev=dbmod.get_state_rev(conn))

    @app.route("/label")
    def label_page():
        conn = get_db()
        entries = [dict(r) for r in conn.execute(
            "SELECT * FROM label_entries WHERE status='active' ORDER BY id")]
        pending_count = conn.execute(
            "SELECT COUNT(*) c FROM label_entries WHERE status='pending'"
        ).fetchone()["c"]
        return render_template("label.html", entries=entries,
                               pending_count=pending_count)

    @app.route("/label/collect", methods=["POST"])
    def collect_label():
        conn = get_db()
        a_id = request.form.get("a_id", type=int)
        b_id = request.form.get("b_id", type=int)
        form_rev = request.form.get("state_rev", type=int)
        if not a_id or not b_id or a_id == b_id:
            flash("印版选择无效，未收录。")
            return redirect(url_for("query_page"))

        # 阶段一（核对，不加写锁）：按当前已提交的印版/观测重新判定。
        # 这里只有只读查询与 CPU 推理，不持有写锁，其他窗口在此期间
        # 仍可正常保存观测。
        rev_judged = dbmod.get_state_rev(conn)
        blocks = load_blocks(conn)
        obs = load_obs(conn)
        idx = {b["id"]: i for i, b in enumerate(blocks)}
        if a_id not in idx or b_id not in idx:
            flash("所选印版已不存在（可能被其他窗口删除），未收录；"
                  "请刷新查询页重试。")
            return redirect(url_for("query_page"))
        res = analyze_pair_safe(blocks, obs, idx, a_id, b_id)
        if res["status"] != "a_first":
            flash(failure_flash_for(res, form_rev, rev_judged))
            return redirect(url_for("query_page", a=a_id, b=b_id))
        a, b = blocks[idx[a_id]], blocks[idx[b_id]]

        # 阶段二（入库）：BEGIN IMMEDIATE 把“入库时再核对 + 唯一落库”
        # 放进同一个写事务，堵住判定之后、入库之前资料被改的交错窗口。
        try:
            with dbmod.immediate_tx(conn):
                rev_now = dbmod.get_state_rev(conn)
                if rev_now != rev_judged:
                    # 核对之后资料又被其他窗口改动：以入库时状态为准重判
                    blocks = load_blocks(conn)
                    obs = load_obs(conn)
                    idx = {b["id"]: i for i, b in enumerate(blocks)}
                    if a_id not in idx or b_id not in idx:
                        flash("所选印版已被删除，本次收录未生效，"
                              "请刷新查询页重试。")
                        return redirect(url_for("query_page"))
                    res = analyze_pair_safe(blocks, obs, idx, a_id, b_id)
                    if res["status"] != "a_first":
                        flash(failure_flash_for(res, form_rev, rev_now))
                        return redirect(url_for("query_page",
                                                a=a_id, b=b_id))
                    a, b = blocks[idx[a_id]], blocks[idx[b_id]]
                _row, action = store_label_entry(conn, a_id, b_id, a, b)
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                flash(LOCK_HINT)
                return redirect(url_for("query_page", a=a_id, b=b_id))
            raise

        if action == "created":
            flash("已收进展签。")
        elif action == "restored":
            flash("同一先后已有待复核记录，已恢复原条目并收进展签。")
        else:
            flash("展签中已有该结论（若另一窗口刚收录，以已存条目为准）。")
        return redirect(url_for("label_page"))

    @app.route("/label/<int:eid>/review", methods=["POST"])
    def review_entry(eid):
        conn = get_db()
        form_rev = request.form.get("state_rev", type=int)

        # 锁外先确认条目仍在；若已被另一窗口移除，给出明确提示而非 404。
        e = conn.execute("SELECT * FROM label_entries WHERE id=?",
                         (eid,)).fetchone()
        if e is None:
            flash(REMOVED_HINT)
            return redirect(url_for("blocks_page"))

        a_id, b_id = e["a_id"], e["b_id"]
        rev_judged = dbmod.get_state_rev(conn)
        blocks = load_blocks(conn)
        obs = load_obs(conn)
        idx = {b["id"]: i for i, b in enumerate(blocks)}

        if a_id not in idx or b_id not in idx:
            conn.execute(
                "UPDATE label_entries SET reason=?, "
                "updated_at=datetime('now','localtime') WHERE id=?",
                ("相关印版已被删除，结论失去依据；请移除该条。", eid))
            conn.commit()
            flash("相关印版已被删除，无法恢复，请在待复核列表移除该条。")
            return redirect(url_for("blocks_page"))

        # 阶段一：锁外复核判定（不阻塞其他窗口保存观测）。
        res = analyze_pair_safe(blocks, obs, idx, a_id, b_id)
        if res["status"] != "a_first":
            flash("复核未通过："
                  + failure_flash_for(res, form_rev, rev_judged))
            return redirect(url_for("blocks_page"))
        a, b = blocks[idx[a_id]], blocks[idx[b_id]]

        # 阶段二：入库事务内重新确认条目存在、资料版本未变，并权威恢复。
        try:
            with dbmod.immediate_tx(conn):
                e2 = conn.execute("SELECT * FROM label_entries WHERE id=?",
                                 (eid,)).fetchone()
                if e2 is None:
                    flash(REMOVED_HINT)
                    return redirect(url_for("blocks_page"))
                rev_now = dbmod.get_state_rev(conn)
                if rev_now != rev_judged:
                    blocks = load_blocks(conn)
                    obs = load_obs(conn)
                    idx = {b["id"]: i for i, b in enumerate(blocks)}
                    if a_id not in idx or b_id not in idx:
                        conn.execute(
                            "UPDATE label_entries SET reason=?, "
                            "updated_at=datetime('now','localtime') WHERE id=?",
                            ("相关印版在复核期间被删除，结论失去依据；"
                             "请移除该条。", eid))
                        flash("相关印版在复核期间被删除，无法恢复，"
                              "请移除该条。")
                        return redirect(url_for("blocks_page"))
                    res = analyze_pair_safe(blocks, obs, idx, a_id, b_id)
                    if res["status"] != "a_first":
                        reason = {
                            "undetermined": "改动后两块版的先后已不能确定",
                            "b_first": "改动后相符印序支持相反的先后",
                            "unsat": "当前观测下不存在相符印序",
                            "timeout": "印序校验超时",
                        }.get(res["status"], "结论失去依据")
                        conn.execute(
                            "UPDATE label_entries SET status='pending', "
                            "reason=?, updated_at=datetime('now','localtime') "
                            "WHERE id=?", (reason, eid))
                        flash("复核未通过："
                              + failure_flash_for(res, form_rev, rev_now))
                        return redirect(url_for("blocks_page"))
                    a, b = blocks[idx[a_id]], blocks[idx[b_id]]
                _row, action = store_label_entry(conn, a_id, b_id, a, b)
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                flash(LOCK_HINT)
                return redirect(url_for("blocks_page"))
            raise

        if action == "restored":
            flash("复核通过，原待复核条目已恢复并重新收进展签。")
        else:
            flash("复核通过，结论已重新收进展签。")
        return redirect(url_for("blocks_page"))

    @app.route("/label/<int:eid>/dismiss", methods=["POST"])
    def dismiss_entry(eid):
        conn = get_db()
        cur = conn.execute("DELETE FROM label_entries WHERE id=?", (eid,))
        conn.commit()
        if cur.rowcount:
            flash("已移除该待复核结论。")
        else:
            flash("该条目已不在待复核列表中（可能已被其他窗口移除）。")
        return redirect(url_for("blocks_page"))

    return app


app = create_app()

if __name__ == "__main__":
    # 多线程开发服务器：多个馆员窗口的查询/收录/观测保存可并发在途；
    # 数据一致性由 SQLite 写事务与唯一索引保证（见 db.py / 本文件路由）。
    app.run(host="0.0.0.0", port=8000, threaded=True)
