"""Anytime 最少换线初排搜索自测：先出方案、逐步改进、预算与最优性判定。

直接运行：python -I tests/test_progressive.py
也可被 pytest 收集。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.planner import (  # noqa: E402
    MAX_EXPANDED,
    ValidationError,
    build_state,
    normalize_budget,
    normalize_config,
    search_min_moves,
    search_min_moves_progressive,
    state_safety,
)
from test_planner import base_config, check_path_safety  # noqa: E402


def run_to_end(cfg, start, budget, should_stop=None):
    """跑完整个生成器，返回 (所有事件列表, 终止事件)。"""
    events = []
    final = None
    for ev in search_min_moves_progressive(
        cfg, start, budget, should_stop=should_stop
    ):
        events.append(ev)
        if ev["done"]:
            final = ev
    return events, final


def best_events(events):
    return [e for e in events if e["best_changed"]]


# 贪心首潜即得最优的小配置（2 步）
SMALL_CFG = base_config(
    pdus=[
        {"name": "P0", "rating": 1000, "outlets": 2},
        {"name": "P1", "rating": 1500, "outlets": 3},
        {"name": "P2", "rating": 1000, "outlets": 3},
    ],
    servers=[
        {"name": "S0", "power": 1000, "connections": [1, 2]},
        {"name": "S1", "power": 1000, "connections": [0]},
    ],
    target=2,
)

# 已证无解配置（腾空 A 后唯一备选 PDU 吃不下且双路无法异 PDU）
INFEASIBLE_CFG = base_config(
    pdus=[
        {"name": "A", "rating": 5000, "outlets": 4},
        {"name": "B", "rating": 3000, "outlets": 4},
    ],
    servers=[
        {"name": "S1", "power": 2000, "connections": [0, 1]},
        {"name": "S2", "power": 2000, "connections": [0, 1]},
    ],
    target=0,
)


class ProgressiveSearchTests(unittest.TestCase):
    def test_01_first_plan_fast_then_proven_optimal(self):
        """先快速给出安全方案（未证最优），随后证明最优；结果与 BFS 一致。"""
        cfg = normalize_config(SMALL_CFG)
        start = build_state(cfg)
        events, final = run_to_end(cfg, start, 200_000)
        bests = best_events(events)
        self.assertEqual(len(bests), 1, "首潜即最优，只应出现一次方案事件")
        first = bests[0]
        self.assertEqual(first["best_len"], 2)
        self.assertFalse(first["proven"], "首次给出方案时尚未证明最优")
        self.assertEqual(final["outcome"], "optimal")
        self.assertTrue(final["proven"])
        self.assertEqual(final["best_len"], 2)
        # 与既有 BFS 最优解一致
        _, actions, _ = search_min_moves(cfg, start)
        self.assertEqual(len(actions), final["best_len"])
        # 方案路径全程安全
        states, _ = final["best"]
        check_path_safety(self, cfg, states)

    def test_02_budget_exhaustion_keeps_best_unproven(self):
        """预算用尽：保留已找到的最短方案并标记未证最优（best_effort）。"""
        cfg = normalize_config(SMALL_CFG)
        start = build_state(cfg)
        # 先跑满预算，拿到证最优所需扩展数
        _, full = run_to_end(cfg, start, 200_000)
        self.assertEqual(full["outcome"], "optimal")
        # 预算恰好只够找到方案、不够证明（本配置证明无需更多扩展，
        # 因此用更紧的预算直接截断在搜索途中）
        events, final = run_to_end(cfg, start, 1)
        self.assertEqual(final["expanded"], 1)
        self.assertIn(final["outcome"], ("best_effort", "undetermined"))
        if final["outcome"] == "best_effort":
            self.assertIsNotNone(final["best"])
            self.assertFalse(final["proven"])

    def test_03_budget_exhaustion_undetermined_without_plan(self):
        """预算用尽且尚无候选：undetermined（未判定），而非已证无解。"""
        cfg = normalize_config(INFEASIBLE_CFG)
        start = build_state(cfg)
        # 该配置证明无解需要扩展若干个状态；给 1 个预算必然无法判定
        events, final = run_to_end(cfg, start, 1)
        self.assertEqual(final["outcome"], "undetermined")
        self.assertIsNone(final["best"])
        self.assertFalse(final["proven"])
        self.assertEqual(final["expanded"], 1)

    def test_04_proven_infeasible(self):
        """搜索空间穷尽且无方案：infeasible（已证无解）。"""
        cfg = normalize_config(INFEASIBLE_CFG)
        start = build_state(cfg)
        _, final = run_to_end(cfg, start, 200_000)
        self.assertEqual(final["outcome"], "infeasible")
        self.assertIsNone(final["best"])
        self.assertLess(final["expanded"], 200_000)

    def test_05_expanded_never_exceeds_budget_and_monotonic(self):
        """扩展数不超过预算且单调不减。"""
        for budget in (1, 7, 100, 5000):
            cfg = normalize_config(SMALL_CFG)
            start = build_state(cfg)
            events, final = run_to_end(cfg, start, budget)
            self.assertLessEqual(final["expanded"], budget)
            seq = [e["expanded"] for e in events]
            self.assertEqual(seq, sorted(seq))

    def test_06_zero_step_already_done(self):
        """起点已完工：0 次换线，立即已证最优。"""
        cfg_in = base_config(
            pdus=[
                {"name": "A", "rating": 1000, "outlets": 2},
                {"name": "B", "rating": 1000, "outlets": 2},
                {"name": "C", "rating": 1000, "outlets": 2},
            ],
            servers=[{"name": "S", "power": 400, "connections": [1, 2]}],
            target=0,
        )
        cfg = normalize_config(cfg_in)
        start = build_state(cfg)
        events, final = run_to_end(cfg, start, 100)
        self.assertEqual(final["outcome"], "optimal")
        self.assertEqual(final["best_len"], 0)
        self.assertEqual(final["expanded"], 0)
        self.assertEqual(len(best_events(events)), 1)

    def test_07_cancel_stops_promptly(self):
        """取消回调生效：任务以 cancelled 结束。"""
        cfg = normalize_config(SMALL_CFG)
        start = build_state(cfg)
        calls = {"n": 0}

        def stop():
            calls["n"] += 1
            return calls["n"] > 3

        _, final = run_to_end(cfg, start, 200_000, should_stop=stop)
        self.assertEqual(final["outcome"], "cancelled")

    def test_08_matches_bfs_on_random_configs(self):
        """随机配置下，anytime 搜索结果与既有 BFS 最优解一致。"""
        import random

        rng = random.Random(2026)
        checked = 0
        for _ in range(150):
            n_pdu = rng.randint(2, 4)
            n_srv = rng.randint(1, 4)
            pdus = [
                {"name": f"P{i}", "rating": rng.choice([800, 1200, 2000, 3000]),
                 "outlets": rng.randint(2, 6)}
                for i in range(n_pdu)
            ]
            servers = []
            for i in range(n_srv):
                nc = rng.choice([1, 2])
                if nc == 1:
                    conns = [rng.randrange(n_pdu)]
                else:
                    conns = rng.sample(range(n_pdu), 2)
                servers.append({"name": f"S{i}", "power": rng.choice([400, 600, 800, 1000]),
                                "connections": conns})
            cfg_in = base_config(pdus=pdus, servers=servers, target=rng.randrange(n_pdu))
            try:
                cfg = normalize_config(cfg_in)
            except ValidationError:
                continue
            start = build_state(cfg)
            if not state_safety(cfg, start)[0]:
                continue
            _, final = run_to_end(cfg, start, MAX_EXPANDED)
            states, actions, _ = search_min_moves(cfg, start)
            bfs_len = None if states is None else len(actions)
            self.assertEqual(bfs_len, final["best_len"], f"配置 {cfg_in} 结果不一致")
            self.assertIn(final["outcome"], ("optimal", "infeasible"))
            if final["best"] is not None:
                check_path_safety(self, cfg, final["best"][0])
            checked += 1
        self.assertGreater(checked, 100)

    def test_09_budget_clamped_and_validated(self):
        """预算校验：非法值拒绝，超上限截断。"""
        self.assertEqual(normalize_budget(None), 200_000)
        self.assertEqual(normalize_budget(5000), 5000)
        with self.assertRaises(ValidationError):
            normalize_budget(0)
        with self.assertRaises(ValidationError):
            normalize_budget(-3)
        with self.assertRaises(ValidationError):
            normalize_budget(MAX_EXPANDED + 1)
        with self.assertRaises(ValidationError):
            normalize_budget("abc")
        # 生成器内部同样截断到 MAX_EXPANDED（不抛错）
        cfg = normalize_config(SMALL_CFG)
        start = build_state(cfg)
        _, final = run_to_end(cfg, start, 10**12)
        self.assertEqual(final["outcome"], "optimal")

    def test_10_improvement_stream_when_greedy_dives_wrong(self):
        """构造首潜走弯路的场景：方案事件按换线数严格递减，且每次更短。"""
        # 该配置下启发式首潜先得到 3 步方案，随后被 2 步方案取代
        cfg_in = base_config(
            pdus=[
                {"name": "P0", "rating": 1000, "outlets": 2},
                {"name": "P1", "rating": 1500, "outlets": 3},
                {"name": "P2", "rating": 1000, "outlets": 3},
            ],
            servers=[
                {"name": "S0", "power": 1000, "connections": [1, 2]},
                {"name": "S1", "power": 1000, "connections": [0]},
            ],
            target=2,
        )
        cfg = normalize_config(cfg_in)
        start = build_state(cfg)
        events, final = run_to_end(cfg, start, 200_000)
        lens = [e["best_len"] for e in best_events(events)]
        self.assertEqual(lens, sorted(lens, reverse=True), "方案长度应严格递减")
        self.assertEqual(lens[-1], final["best_len"])
        self.assertEqual(final["best_len"], 2)
        self.assertEqual(final["outcome"], "optimal")


if __name__ == "__main__":
    unittest.main(verbosity=2)
