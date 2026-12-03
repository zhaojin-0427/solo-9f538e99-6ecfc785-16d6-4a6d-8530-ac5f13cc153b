"""套色版画印序推理核心。

模型：
- 至多 12 块印版，每版印一次，后印的墨盖住先印的。
- 每块版有墨色（字符串）与 32x32 方格内的着墨位置集合。
- 观测 = 成品格图上部分格子的墨色记录；未标的格不参与判断。

一条印序（块的全排列）与观测相符，当且仅当每个被观测格子上
"最后印到该格的版"的墨色等于观测色。

推理思路：对每个观测格子，指定一块"责任版" r（墨色与观测一致），
则 r 必须晚于所有其他印到该格的版。于是一条印序相符，当且仅当
它是某组责任版选择所产生先后约束的线性扩展。回溯枚举责任版选择，
用传递闭包增量维护先后关系并检测环，即可判定/构造相符印序。
"""


class SearchBudgetExceeded(Exception):
    """回溯步数超过预算（12 块版内实际几乎不会触发，仅作保险）。"""


SEARCH_BUDGET = 100_000


def build_cell_data(blocks, observations):
    """整理每个观测格子：印到它的版列表 B 与可作责任版的候选列表 C。"""
    cell_blocks = {}
    for idx, b in enumerate(blocks):
        for cell in b["cells"]:
            cell_blocks.setdefault(cell, []).append(idx)
    data = []
    for cell, color in observations.items():
        B = cell_blocks.get(cell, [])
        C = [i for i in B if blocks[i]["color"] == color]
        data.append((B, C))
    # 候选少的格子先定，约束传播更快
    data.sort(key=lambda t: (len(t[1]), -len(t[0])))
    return data


class OrderSolver:
    """对一组（印版, 观测）求解相符印序。每次任务建议新建实例。"""

    def __init__(self, blocks, observations):
        self.n = len(blocks)
        self.data = build_cell_data(blocks, observations)
        # reach[i][j] 为真表示已约束 i 先于 j（传递闭包）
        self.reach = [[False] * self.n for _ in range(self.n)]
        self.steps = 0

    def _add_edge(self, u, v):
        """加入约束 "u 先于 v"。

        返回新增的传递闭包对列表（用于撤销）；若与已有约束成环返回 None。
        """
        reach = self.reach
        if reach[v][u]:
            return None
        if reach[u][v]:
            return []
        preds = [i for i in range(self.n) if reach[i][u] or i == u]
        succs = [j for j in range(self.n) if reach[v][j] or j == v]
        added = []
        for i in preds:
            row = reach[i]
            for j in succs:
                if not row[j]:
                    row[j] = True
                    added.append((i, j))
        return added

    @staticmethod
    def _undo(reach, added_all):
        for pairs in added_all:
            for i, j in pairs:
                reach[i][j] = False

    def search(self, extra_edges=()):
        """找一个符合观测且满足 extra_edges（(i, j) 表示 i 先于 j）的完整印序。

        返回块下标列表（先印 -> 后印）；不存在返回 None。
        """
        prefix_added = []
        for u, v in extra_edges:
            r = self._add_edge(u, v)
            if r is None:
                self._undo(self.reach, prefix_added)
                return None
            prefix_added.append(r)
        try:
            return self._backtrack(0)
        finally:
            self._undo(self.reach, prefix_added)

    def _backtrack(self, k):
        self.steps += 1
        if self.steps > SEARCH_BUDGET:
            raise SearchBudgetExceeded()
        if k == len(self.data):
            return self._linear_extension()
        B, C = self.data[k]
        for r in C:
            added_all = []
            ok = True
            for x in B:
                if x == r:
                    continue
                res = self._add_edge(x, r)
                if res is None:
                    ok = False
                    break
                added_all.append(res)
            out = self._backtrack(k + 1) if ok else None
            self._undo(self.reach, added_all)
            if out is not None:
                return out
        return None

    def _linear_extension(self):
        """对当前先后约束（无环）取一个拓扑序，取下标最小者保证确定性。"""
        indeg = [0] * self.n
        for i in range(self.n):
            for j in range(self.n):
                if self.reach[i][j]:
                    indeg[j] += 1
        order = []
        available = [i for i in range(self.n) if indeg[i] == 0]
        while available:
            u = min(available)
            available.remove(u)
            order.append(u)
            for v in range(self.n):
                if self.reach[u][v]:
                    indeg[v] -= 1
                    if indeg[v] == 0:
                        available.append(v)
        return order


def has_solution(blocks, observations):
    """是否存在至少一条符合观测的印序。"""
    return OrderSolver(blocks, observations).search() is not None


def analyze_pair(blocks, observations, ia, ib):
    """分析块 ia 与 ib 在全部相符印序中的先后。

    返回 dict，status 取值：
    - 'a_first'      所有相符印序中 ia 都先于 ib（附一条见证 order）
    - 'b_first'      所有相符印序中 ib 都先于 ia（附一条见证 order）
    - 'undetermined' 先后不能确定（附两条先后相反、都符合观测的完整印序
                     order_ab：ia 先于 ib；order_ba：ib 先于 ia）
    - 'unsat'        没有任何相符印序
    - 'timeout'      超出搜索预算
    """
    solver = OrderSolver(blocks, observations)
    try:
        w_ab = solver.search(extra_edges=((ia, ib),))
        w_ba = solver.search(extra_edges=((ib, ia),))
    except SearchBudgetExceeded:
        return {"status": "timeout"}
    if w_ab is not None and w_ba is not None:
        return {"status": "undetermined", "order_ab": w_ab, "order_ba": w_ba}
    if w_ab is not None:
        return {"status": "a_first", "order": w_ab}
    if w_ba is not None:
        return {"status": "b_first", "order": w_ba}
    return {"status": "unsat"}


def check_order(blocks, order, observations):
    """校验一条完整印序是否符合观测（供测试与自检使用）。"""
    pos = {b: i for i, b in enumerate(order)}
    cell_blocks = {}
    for idx, b in enumerate(blocks):
        for cell in b["cells"]:
            cell_blocks.setdefault(cell, []).append(idx)
    for cell, color in observations.items():
        B = cell_blocks.get(cell, [])
        if not B:
            return False
        top = max(B, key=lambda i: pos[i])
        if blocks[top]["color"] != color:
            return False
    return True
