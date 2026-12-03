"""核心推理 logic.py 的测试。

包含确定性用例，以及与小规模暴力枚举全排列对照的随机模糊测试。
"""

import itertools
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import logic


def make_blocks(specs):
    """specs: [(color, cells), ...]"""
    return [{"id": i + 1, "name": f"版{i + 1}", "color": c, "cells": set(cells)}
            for i, (c, cells) in enumerate(specs)]


def test_forced_order_simple():
    # A(红)、B(蓝) 都印 (0,0)，观测为蓝 -> B 必须后印
    blocks = make_blocks([("红", [(0, 0)]), ("蓝", [(0, 0)])])
    obs = {(0, 0): "蓝"}
    res = logic.analyze_pair(blocks, obs, 0, 1)
    assert res["status"] == "a_first"
    assert logic.check_order(blocks, res["order"], obs)


def test_forced_order_reverse():
    blocks = make_blocks([("红", [(0, 0)]), ("蓝", [(0, 0)])])
    obs = {(0, 0): "红"}
    res = logic.analyze_pair(blocks, obs, 0, 1)
    assert res["status"] == "b_first"
    assert logic.check_order(blocks, res["order"], obs)


def test_undetermined_gives_two_opposite_witnesses():
    # 两块版互不相干 -> 先后不能确定，需给出两条相反且都符合的完整印序
    blocks = make_blocks([("红", [(0, 0)]), ("蓝", [(1, 1)])])
    obs = {(0, 0): "红", (1, 1): "蓝"}
    res = logic.analyze_pair(blocks, obs, 0, 1)
    assert res["status"] == "undetermined"
    w_ab, w_ba = res["order_ab"], res["order_ba"]
    assert sorted(w_ab) == [0, 1] and sorted(w_ba) == [0, 1]  # 完整印序
    assert w_ab.index(0) < w_ab.index(1)   # 甲：A 先于 B
    assert w_ba.index(1) < w_ba.index(0)   # 乙：B 先于 A
    assert logic.check_order(blocks, w_ab, obs)
    assert logic.check_order(blocks, w_ba, obs)


def test_unsat_when_no_candidate_block():
    blocks = make_blocks([("红", [(0, 0)]), ("红", [(1, 1)])])
    obs = {(0, 0): "蓝"}   # 没有版能印出蓝
    assert not logic.has_solution(blocks, obs)
    assert logic.analyze_pair(blocks, obs, 0, 1)["status"] == "unsat"


def test_unsat_when_cell_uninked():
    blocks = make_blocks([("红", [(0, 0)])])
    assert not logic.has_solution(blocks, {(5, 5): "红"})


def test_chain_constraints():
    # A 红 {(0,0)}，B 蓝 {(0,0),(1,0)}，C 绿 {(1,0)}
    # 观测 (0,0)=蓝 -> B 晚于 A；(1,0)=绿 -> C 晚于 B => A 先于 C 被传递确定
    blocks = make_blocks([
        ("红", [(0, 0)]),
        ("蓝", [(0, 0), (1, 0)]),
        ("绿", [(1, 0)]),
    ])
    obs = {(0, 0): "蓝", (1, 0): "绿"}
    res = logic.analyze_pair(blocks, obs, 0, 2)
    assert res["status"] == "a_first"
    assert logic.check_order(blocks, res["order"], obs)


def test_same_color_multiple_blocks():
    # 同色可有多版：R1、R2 皆红，B 蓝；观测 (0,0)=红 -> B 不能最后
    blocks = make_blocks([
        ("红", [(0, 0)]),
        ("红", [(0, 0)]),
        ("蓝", [(0, 0)]),
    ])
    obs = {(0, 0): "红"}
    assert logic.has_solution(blocks, obs)
    # B 与 R1 之间不能确定（R2 可垫在最后）
    assert logic.analyze_pair(blocks, obs, 2, 0)["status"] == "undetermined"
    # 但 R1 与 R2 也不能确定（同色对称）
    assert logic.analyze_pair(blocks, obs, 0, 1)["status"] == "undetermined"


def test_same_color_forced():
    # B 蓝、R 红都印 (0,0)，观测红 -> R 必晚于 B
    blocks = make_blocks([("蓝", [(0, 0)]), ("红", [(0, 0)])])
    obs = {(0, 0): "红"}
    res = logic.analyze_pair(blocks, obs, 0, 1)
    assert res["status"] == "a_first"


def test_empty_observations_everything_undetermined():
    blocks = make_blocks([("红", [(0, 0)]), ("蓝", [(1, 1)]), ("绿", [])])
    res = logic.analyze_pair(blocks, {}, 0, 2)
    assert res["status"] == "undetermined"
    assert logic.check_order(blocks, res["order_ab"], {})
    assert logic.check_order(blocks, res["order_ba"], {})


# ---------- 与暴力枚举对照的随机模糊测试 ----------

def brute_status(blocks, obs, ia, ib):
    """枚举全部排列，返回 ('a_first'|'b_first'|'undetermined'|'unsat')。"""
    n = len(blocks)
    has_ab = has_ba = False
    for perm in itertools.permutations(range(n)):
        if logic.check_order(blocks, list(perm), obs):
            if perm.index(ia) < perm.index(ib):
                has_ab = True
            else:
                has_ba = True
            if has_ab and has_ba:
                return "undetermined"
    if has_ab:
        return "a_first"
    if has_ba:
        return "b_first"
    return "unsat"


def test_fuzz_against_brute_force():
    rng = random.Random(20261202)
    colors = ["红", "蓝", "绿"]
    for trial in range(300):
        n = rng.randint(2, 5)
        blocks = []
        for i in range(n):
            cells = {(rng.randrange(4), rng.randrange(4))
                     for _ in range(rng.randint(0, 5))}
            blocks.append({"id": i + 1, "name": f"版{i + 1}",
                           "color": rng.choice(colors), "cells": cells})
        obs = {}
        for _ in range(rng.randint(0, 6)):
            obs[(rng.randrange(4), rng.randrange(4))] = rng.choice(colors)
        # has_solution 与暴力一致
        any_sat = brute_status(blocks, obs, 0, 1) != "unsat"
        assert logic.has_solution(blocks, obs) == any_sat, (trial, blocks, obs)
        # 每对版的先后结论与暴力一致
        for ia in range(n):
            for ib in range(n):
                if ia == ib:
                    continue
                expected = brute_status(blocks, obs, ia, ib)
                res = logic.analyze_pair(blocks, obs, ia, ib)
                assert res["status"] == expected, (trial, ia, ib, blocks, obs, res)
                # 见证印序必须真实符合观测且方向正确
                if expected == "undetermined":
                    w1, w2 = res["order_ab"], res["order_ba"]
                    assert logic.check_order(blocks, w1, obs)
                    assert logic.check_order(blocks, w2, obs)
                    assert w1.index(ia) < w1.index(ib)
                    assert w2.index(ib) < w2.index(ia)
                elif expected in ("a_first", "b_first"):
                    w = res["order"]
                    assert logic.check_order(blocks, w, obs)
                    first = ia if expected == "a_first" else ib
                    second = ib if expected == "a_first" else ia
                    assert w.index(first) < w.index(second)
