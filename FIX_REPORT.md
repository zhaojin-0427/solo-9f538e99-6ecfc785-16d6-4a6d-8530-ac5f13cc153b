# 展签收录/复核并发一致性修复报告

日期：2026-12-03
范围：查询页「收进展签」（`/label/collect`）与印版编辑页待复核列表的「复核」（`/label/<eid>/review`）/「移除」（`/label/<eid>/dismiss`），
以及支撑它们的 SQLite 持久层（`db.py`）、页面表单（`templates/query.html`、`templates/blocks.html`）与 Compose 交付（`docker-compose.yml`）。

## 1. 问题复现（修复前基线）

在原代码上用 8 个线程带屏障同时 POST `/label/collect`（同一有向先后 甲先于乙，资料确定成立）：

```
RACE1 collect statuses: [302, 302, 302, 302, 302, 302, 302, 302]
RACE1 label rows: [(1, 'active'), (2, 'active'), (3, 'active')] => count 3
RACE2 review missing status: 404
```

即：

1. 「判定（查询页推理）之后、入库之前」另一窗口提交观测改动，旧请求仍按旧判定插入展签——
   原代码在 `collect` 开头虽会重算一次，但「重算 → SELECT 旧条目 → INSERT/UPDATE → commit」不是原子的，
   并发改动可落在重算与写入之间；而观测改动事务里的展签复核只处理当时已存在的 active 条目，
   抢在其后插入的失据条目不会被立即撤下，于是网页可能挂出已失去依据的先后。
2. 两个窗口同时收录同一先后，`label_entries` 无唯一约束，SELECT-then-INSERT 竞态产生两条 active。
3. 待复核条目被另一窗口「移除」后，本窗口再点「复核」直接 `abort(404)`，没有任何「已移除」提示。
4. 修复方式不能把推理放进全局写锁：核对印序期间其他窗口仍须能保存观测。

## 2. 修复内容

### 2.1 持久层 `db.py`（沿用原 SQLite 卷与路径）

- 新增 `app_meta(key,value)` 表与单调递增的 `state_rev` 资料版本号；
  `get_state_rev()` / `bump_state_rev()` 辅助函数。
- 新增唯一索引 `idx_label_pair ON label_entries(a_id, b_id)`：**同一有向先后（a 先于 b）全局只允许一条**。
- `init_db()` 对旧卷幂等迁移：先把历史并发产生的同 `(a_id,b_id)` 重复条目合并
  （优先保留 active；同状态保留最早 id，即最初收录/恢复的原条目），再建唯一索引，
  并种子 `state_rev='0'`。原有 `./data/printshop.db`（或 `PRINTSHOP_DB` 指向的库）可直接启动升级，不换卷、不改路径。
- 新增 `immediate_tx(conn)` 上下文：`BEGIN IMMEDIATE` 立即取得保留锁，
  把「入库时复核 + 唯一落库」串行化；正常退出提交，异常/已回滚时安全清理。
- 连接超时 10s、`busy_timeout=5000` 保留，写竞争等待而非立即报错。

### 2.2 应用层 `app.py`

- **资料改动与版本/复核同事务**：`finalize_change()` 在校验有解、`revalidate_labels()`
  把失去依据的 active 结论转 pending 之后，于同一事务内 `bump_state_rev()` 再 `commit()`。
  因此「观测/印版改动生效」「失据结论转待复核」「版本号前进」三者原子可见；
  观测改动较晚入库时，照常把失去依据的结论转为待复核（原有规则不变）。
- **收录 `/label/collect` 改为两阶段**：
  1. 阶段一（核对，**不加写锁**）：读取当前已提交的印版/观测并 `analyze_pair`；
     这一步只有只读查询与 CPU 推理，不持锁，核对期间其他窗口保存观测不受阻。
     不成立即按当前状态给出原因并重定向回查询页。
  2. 阶段二（入库）：进入 `BEGIN IMMEDIATE` 事务，重读 `state_rev`：
     - 若版本与阶段一不同（核对后资料又被改过），**以入库时状态重新推理**；
       仍确定同一方向才落库，否则回滚（提交空事务）并提示
       「印版或观测资料在判定之后有改动……请刷新查询页核对后重试」。
     - 调用新的 `store_label_entry()` 按 `(a_id,b_id)` 落库：无记录则插入；
       已有 **pending** 记录则把**原 id 那条**恢复为 active（刷新版名/墨色快照、清空 reason）；
       已有 active 则复用并刷新快照。`INSERT` 撞唯一索引时捕获 `IntegrityError` 转为复用，双保险。
  3. 锁等待超时（OperationalError locked/busy）返回「其他窗口正在保存，请稍后重试」提示，不出现 500。
- **复核 `/label/<eid>/review` 同样两阶段**：
  - 锁外先查条目：不存在（已被另一窗口移除）→ flash「该条目在复核入库前已被其他窗口移除，本次复核未生效」并 302 回 `/blocks`，**不再 404**。
  - 锁外完成一次判定；不通过则保持 pending 并提示原因/重试。
  - 入库事务内**再次按主键确认 eid 存在**（堵住「检查后、入库前被移除」）；
    版本变化则用入库时资料重判，不通过时把该条维持/刷新为 pending 及原因；
    通过则经 `store_label_entry()` 恢复原条目。
  - 印版已被删除的分支改为更新原因并引导「移除该条」，不再无提示落空。
- **移除 `/label/<eid>/dismiss`**：按 `rowcount` 区分「已移除」与「条目已不在（可能被另一窗口移除）」。
- `/query` 与 `/blocks` 渲染时把当前 `state_rev` 传给模板；查询页收录表单、
  编辑页每条待复核的复核表单都带 `state_rev` 隐藏令牌（仅用于识别「页面判定后资料是否变过」，
  最终效力仍以入库事务内的重判为准）。
- `app.py` 入口显式 `app.run(..., threaded=True)`（Flask 3 本就默认 True），
  保证多个馆员窗口的请求可并发在途，配合 SQLite 锁与短临界区使用。
- 新增 `analyze_pair_safe()`（超时不抛出路由）、`failure_flash_for()`（版本变化时带「资料有变/重试」文案）、
  `RETRY_HINT` / `REMOVED_HINT` / `LOCK_HINT` 统一提示。

### 2.3 页面与交付

- `templates/query.html`：收录表单增加 `state_rev` 隐藏域，并补充「以入库时资料为准、变动提示重试、并发只存一条」说明。
- `templates/blocks.html`：待复核区增加操作说明；每个复核表单带 `state_rev`。
- `docker-compose.yml`：**卷映射 `./data:/app/data`、端口 `8000:8000`、构建上下文 `.`、
  `PRINTSHOP_DB=/app/data/printshop.db`（Dockerfile ENV）全部不变**；新增 `healthcheck`
  （`python -c` 访问 `/blocks`），便于确认容器可启动。
- `Dockerfile` 无需改动（python:3.12-slim + `requirements.txt` + `CMD ["python","app.py"]`）。
- `.gitignore` / `.dockerignore` 增加 `.pylibs/`、`.venv/`（本地验证用依赖目录不进上下文/镜像）。
- 新增 `tests/test_concurrency.py`（9 个用例，见下）。

### 2.4 交错正确性如何被封闭

- 所有印版/观测写操作都经过 `finalize_change()`，其「改动 + 展签复核 + 版本号」在一个事务提交；
  写事务由 SQLite 保留锁 + `busy_timeout` 串行化。
- 收录/复核的**判定在锁外完成**（不阻塞观测保存），**生效判定与写入在 `BEGIN IMMEDIATE` 事务内完成**：
  事务内读到的资料是该写事务开始时已提交的最新状态，且持锁期间其他写者无法提交，
  因而「入库时的印版和观测能确定该先后」是落库的充分条件。
- 若收录/复核先提交、随后观测改动才入库，后者的 `revalidate_labels()` 会在同一事务内
  把新失据的 active 条目转为 pending（既有机制，现在覆盖并发新插入的条目）。
- 同一有向先后由唯一索引 + 事务内按对复用保证「只存一条、pending 恢复原 id」；
  复核目标行在事务内二次存在性检查，覆盖「复核入库前被移除」。

## 3. 实测结果

### 3.1 自动化测试（沙箱 Python 3.11.2 + Flask 3.1.3 + pytest 9.2.0；依赖装于用户 site / 本地 target）

命令（README 同款）：

```bash
python -m pytest tests/ -q
# 结果：29 passed in ~2.0s
```

其中原有 20 个用例全部保持通过（录入、观测、无解回滚、查询双印序、收录幂等、撤下、复核恢复、删版撤下、12 版上限、页面渲染、逻辑模糊测试等）。
新增 `tests/test_concurrency.py` 9 个用例全部通过：

| 用例 | 验证点 |
| --- | --- |
| `test_concurrent_collect_same_pair_single_row` | 10 线程屏障并发收录同一先后 → 全 302，`label_entries` 仅 1 条 active |
| `test_concurrent_collect_restores_pending_original_row` | 8 并发收录一个已 pending 的同对条目 → 仅 1 行且 **id 等于原 pending 条目**、状态 active |
| `test_collect_with_stale_rev_after_material_change_prompts_retry` | 用旧 `state_rev` 令牌、观测反转后收录 → 跟随页含「重试/改动」提示，0 条入库，刷新查询显示相反结论 |
| `test_review_unknown_entry_prompts_removed_instead_of_404` | 复核不存在 eid → 200 页面含「已被其他窗口移除」 |
| `test_review_after_dismiss_prompts_removed` | 先移除再复核 → 提示移除且表为空 |
| `test_concurrent_review_and_dismiss_race_is_consistent` | 6 复核 + 1 移除屏障并发 → 无错误；每条复核响应均为「复核通过」或「已被其他窗口移除」；终态 ≤1 行且若存在即原 eid active |
| `test_observe_save_proceeds_while_analysis_in_progress` | monkeypatch 让 `analyze_pair` 阻塞在事件上（模拟核对耗时），另一线程保存观测 <3s 成功，放行后查询页 200 且结论正确 |
| `test_interleaved_collect_and_observation_saves_keep_invariants` | 24 次观测颜色翻转 + 12 次并发收录交错；所有保存成功；无重复有向对；每条 active 在最终资料下 `analyze_pair` 均为 `a_first` |
| `test_legacy_volume_migration_dedups_and_creates_unique_index` | 用旧 schema 造含 3 条同对重复（2 active + 1 pending）的 SQLite 卷 → `create_app` 迁移后保留最早 active 1 条、唯一索引存在、`state_rev` 种子为 0、重复插入抛 `IntegrityError` |

### 3.2 真实 HTTP  Socket 级自测（等价容器 CMD）

以 `PRINTSHOP_DB=/tmp/ps-http/live.db python app.py`（即 Dockerfile 的 `CMD ["python","app.py"]` 与 `PRINTSHOP_DB` 方式）
在 `0.0.0.0:8000` 启动真实 Werkzeug 服务，用多线程 `http.client`/`urllib` 脚本（`/tmp/ps-http/live_check.py`）打真实 HTTP：

```
setup ok: a(红)=1, b(蓝)=2; obs(0,0)=蓝 => 甲先于乙
A query page conclusion shown, state_rev=5
A blocks page renders (review-form token checked once pending exists)
B concurrent collect statuses=[302] rows=[{'id': 1, 'status': 'active', 'a_id': 1, 'b_id': 2}]
C interleaved flips all-ok=True statuses=[200]; collect=[302]
C final invariant ok; obs(0,0)='蓝'; entries=[{'id': 1, 'status': 'pending', 'reason': '改动后相符印序支持相反的先后'}]
D stale-token collect -> 302 Location=/query?a=1&b=2
D retry prompt rendered on followed page
D no baseless active entry after the later observation commit
E blocks pending list renders review form with token for eid=1
E review-after-remove (eid=1) renders removed notice
E2 race outcomes=[('dismiss', 302), 200, 200, 200, 200, 200, 200] review-body-ok=[True x6]
E2 concurrent review/dismiss consistent
ALL HTTP CHECKS PASSED
```

服务端访问日志状态码统计：`200 × 45`、`302 × 39`，**无 404/500、无 Traceback、无 database is locked**。

修复前的同一竞态脚本（`/tmp/ps-repro/repro_race.py`）在修复后复跑：

```
RACE1 collect statuses: [302 x8]
RACE1 label rows: [(1, 'active')] => count 1      # 修复前为 3 条
RACE2 review missing status: 302                   # 修复前为 404
```

### 3.3 启动与 Compose 交付核对

- `docker-compose.yml` 经 PyYAML 解析并断言：`build: .`、`8000:8000`、`./data:/app/data`、healthcheck 均在。
- 用默认卷路径（不设 `PRINTSHOP_DB`，解析到 `/workspace/data/printshop.db`，与容器内 `/app/data/printshop.db` 同构）启动 `app.py`：
  `GET /` → 302 `/blocks`；`/blocks`、`/observe`、`/query`、`/label` 均 200。
- 会话开始时由旧代码测试运行生成的旧 schema `./data/printshop.db` 已被新 `init_db` 自动迁移：
  存在 `app_meta` 表与 `idx_label_pair` 唯一索引，`state_rev='0'`，业务表为空。
- 本沙箱**没有 docker CLI / daemon**（`docker: command not found`，无 `/var/run/docker.sock`），
  因此未能在此环境实际执行 `docker compose up --build`；已用「同一 Dockerfile 基础命令 + 同一环境变量/卷路径语义」的本地进程完成启动与全部流程实测。
  在有 Docker 的机器上按 README 执行 `docker compose up --build` 即可，容器健康检查会访问 `/blocks`。

## 4. 待补项 / 已知限制

1. **Docker 实机启动未在本沙箱执行**（环境无 Docker）；Compose 文件与 Dockerfile 已做静态校验和等价运行验证，
   需在交付环境跑一次 `docker compose up --build` 与 `docker compose ps`（healthcheck）确认。
2. 仍是单进程 Flask 开发服务器 + SQLite 单写者模型；并发写靠 `BEGIN IMMEDIATE` + `busy_timeout=5s` 串行，
   对馆内单机、几个馆员窗口的交错操作足够（实测线程压力下无锁错误）。若将来多机/多进程高并发，
   建议启用 WAL 或迁移 PostgreSQL，并以 gunicorn 多 worker 部署。
3. `state_rev` 是「印版/观测资料」的粗粒度版本：任何印版或观测改动（含与当前结论无关的格子）都会 +1；
   旧令牌在入库事务中发现版本变化时会**重新推理**，只要入库时资料仍确定该先后就照常生效，
   只有判定不再成立才提示重试——这是有意的保守语义，避免误拒仍成立的收录。
4. 目前同一有向对唯一；若结论方向整体反转，旧方向条目保持 pending、新方向可另存 active，
   两者不会互相自动删除（任务要求的「同一先后只存一条 / 恢复原条目」已满足）。
   后续可在收录相反方向时提示馆员处理旧的反向待复核条目。
5. 仍无用户登录与操作审计（README 原已知限制）；本次未改变这一范围。
6. 本地验证用的依赖目录 `/workspace/.pylibs` 与用户 site 包仅为沙箱无系统 pip/venv 时的测试手段，
   已被 `.gitignore`/`.dockerignore` 排除，不影响镜像构建与交付代码。

## 5. 改动文件清单

- `db.py`：版本表/版本号、唯一索引、旧卷迁移去重、`immediate_tx`、连接超时。
- `app.py`：`finalize_change` 版本原子递增；收录/复核两阶段原子化与重试/移除/忙碌提示；`store_label_entry` 唯一复用恢复；dismiss 幂等提示；页面传 `state_rev`。
- `templates/query.html`：收录表单令牌与说明。
- `templates/blocks.html`：复核表单令牌与待复核说明。
- `docker-compose.yml`：新增 healthcheck（卷/端口/路径不变）。
- `.gitignore`、`.dockerignore`：排除本地依赖目录。
- `tests/test_concurrency.py`：新增 9 个并发/交错/迁移回归用例。
- `README.md`：补充本次修复与测试说明。
- `FIX_REPORT.md`：本报告。
