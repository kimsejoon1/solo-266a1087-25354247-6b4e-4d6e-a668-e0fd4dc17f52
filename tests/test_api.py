"""Flask 接口层自测：/api/plan、/api/plan/start 任务、/api/replan、/api/health 与错误处理。

直接运行：python -I tests/test_api.py
"""

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402


def sample_config():
    return {
        "target_pdu": 0,
        "pdus": [
            {"name": "A", "rating": 2000, "outlets": 4, "disabled_outlets": []},
            {"name": "B", "rating": 2000, "outlets": 4, "disabled_outlets": []},
            {"name": "C", "rating": 2000, "outlets": 4, "disabled_outlets": []},
        ],
        "servers": [
            {"name": "S1", "power": 1000, "connections": [0, 1]},
            {"name": "S2", "power": 800, "connections": [0, 2]},
        ],
    }


def wait_job(client, job_id, timeout=30.0):
    """轮询任务直到结束，返回终止快照。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = client.get(f"/api/plan/jobs/{job_id}")
        assert resp.status_code == 200, resp.data
        job = resp.get_json()["job"]
        if job["status"] == "done":
            return job
        time.sleep(0.05)
    raise AssertionError("搜索任务超时未结束")


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.client = self.app.test_client()

    def test_health_and_index(self):
        self.assertEqual(self.client.get("/api/health").get_json(), {"status": "ok"})
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("PDU".encode(), page.data)

    def test_plan_success_both_objectives(self):
        for obj in ("moves", "peak"):
            resp = self.client.post("/api/plan", json={**sample_config(), "objective": obj})
            self.assertEqual(resp.status_code, 200, resp.data)
            data = resp.get_json()
            self.assertTrue(data["ok"])
            plan = data["plan"]
            self.assertTrue(plan["feasible"])
            self.assertEqual(plan["objective"], obj)
            self.assertNotIn(plan["target_pdu"], plan["final"]["state"])
            self.assertIn("steps", plan)
            self.assertIn("peak_rate", plan)

    def test_plan_invalid_payload(self):
        resp = self.client.post("/api/plan", json={"pdus": [], "servers": [], "target_pdu": 0})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json()["ok"])

        resp2 = self.client.post("/api/plan", data="not-json")
        self.assertEqual(resp2.status_code, 400)

    def test_plan_infeasible_returns_200_with_flag(self):
        cfg = sample_config()
        # 初始安全，但腾空 A 后唯一备选 PDU 无法同时满足双路异 PDU/容量
        cfg["pdus"] = [
            {"name": "A", "rating": 5000, "outlets": 4},
            {"name": "B", "rating": 5000, "outlets": 4},
            {"name": "C", "rating": 5000, "outlets": 1},
        ]
        cfg["servers"] = [
            {"name": "S1", "power": 2000, "connections": [0, 1]},
            {"name": "S2", "power": 2000, "connections": [0, 2]},
        ]
        resp = self.client.post("/api/plan", json=cfg)
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["plan"]["feasible"])
        self.assertIn("reason", data["plan"])
        self.assertIn("current_snapshot", data["plan"])

    def test_replan_after_failure_flow(self):
        # 先生成方案
        resp = self.client.post("/api/plan", json=sample_config())
        plan = resp.get_json()["plan"]
        step0 = plan["steps"][0]
        self.assertEqual(step0["action"], "move")

        # 模拟拔线后插接失败：线悬空，停用目标插座，带实接插座回传
        current = plan["initial"]["state"][:]
        current[step0["cord_index"]] = None
        outlets = {}
        for idx, w in enumerate(plan["initial"]["wiring"]):
            if w["pdu"] is not None and idx != step0["cord_index"]:
                outlets[str(idx)] = [w["pdu"], w["outlet"]]

        replan_resp = self.client.post("/api/replan", json={
            "config": sample_config(),
            "objective": "moves",
            "current_connections": current,
            "current_outlets": outlets,
            "extra_disabled": [[step0["dst_pdu"], step0["dst_outlet"]]],
        })
        self.assertEqual(replan_resp.status_code, 200, replan_resp.data)
        new_plan = replan_resp.get_json()["plan"]
        self.assertTrue(new_plan["feasible"])
        # 新方案不得再使用被停用的插座
        for st in new_plan["steps"]:
            if st.get("dst_pdu") == step0["dst_pdu"]:
                self.assertNotEqual(st["dst_outlet"], step0["dst_outlet"])

    def test_replan_missing_fields(self):
        resp = self.client.post("/api/replan", json={"config": {}})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json()["ok"])

    def test_replan_unsafe_current_rejected(self):
        # 当前接线本身过载：返回 400 而不是给出危险方案
        cfg = sample_config()
        cfg["pdus"][1]["rating"] = 100  # B 额定调到极低
        resp = self.client.post("/api/replan", json={
            "config": cfg,
            "objective": "moves",
            "current_connections": [0, 1, 0, 2],
        })
        self.assertEqual(resp.status_code, 400)
        self.assertIn("不安全", resp.get_json()["error"])

    # ---------------- 初排搜索任务（anytime） ----------------

    def test_plan_job_lifecycle_optimal(self):
        """任务从搜索中到已证最优：先出方案（未证最优），终态已证最优。"""
        resp = self.client.post("/api/plan/start",
                                json={**sample_config(), "max_expanded": 200000})
        self.assertEqual(resp.status_code, 200, resp.data)
        job_id = resp.get_json()["job_id"]
        self.assertEqual(resp.get_json()["max_expanded"], 200000)

        saw_searching_with_plan = False
        deadline = time.time() + 30
        final = None
        while time.time() < deadline:
            job = self.client.get(f"/api/plan/jobs/{job_id}").get_json()["job"]
            self.assertLessEqual(job["expanded"], job["max_expanded"])
            if job["status"] == "searching" and job["plan"]:
                saw_searching_with_plan = True
                self.assertFalse(job["proven_optimal"], "搜索中给出的方案不应标记已证最优")
            if job["status"] == "done":
                final = job
                break
            time.sleep(0.05)
        self.assertIsNotNone(final, "任务超时")
        self.assertEqual(final["outcome"], "optimal")
        self.assertTrue(final["proven_optimal"])
        self.assertTrue(final["plan"]["feasible"])
        self.assertEqual(final["plan"]["move_count"], 2)
        self.assertTrue(saw_searching_with_plan, "应当观察到“搜索进行中但已有方案”的中间态")

    def test_plan_job_budget_exhausted_best_effort(self):
        """预算只够找方案、不够证明：best_effort，保留方案且未证最优。"""
        # 该配置找到 2 步方案只需扩展 2 个状态，但证明最优需要继续扩展；
        # 预算 1 让任务在证明前停止
        resp = self.client.post("/api/plan/start",
                                json={**sample_config(), "max_expanded": 1})
        self.assertEqual(resp.status_code, 200)
        job = wait_job(self.client, resp.get_json()["job_id"])
        self.assertEqual(job["expanded"], 1)
        self.assertIn(job["outcome"], ("best_effort", "undetermined"))
        self.assertFalse(job["proven_optimal"])

    def test_plan_job_budget_undetermined(self):
        """预算用尽且无候选：undetermined（未判定），区别于已证无解。"""
        cfg = sample_config()
        cfg["pdus"] = [
            {"name": "A", "rating": 5000, "outlets": 4},
            {"name": "B", "rating": 3000, "outlets": 4},
        ]
        cfg["servers"] = [
            {"name": "S1", "power": 2000, "connections": [0, 1]},
            {"name": "S2", "power": 2000, "connections": [0, 1]},
        ]
        resp = self.client.post("/api/plan/start", json={**cfg, "max_expanded": 1})
        self.assertEqual(resp.status_code, 200)
        job = wait_job(self.client, resp.get_json()["job_id"])
        self.assertEqual(job["outcome"], "undetermined")
        self.assertIsNotNone(job["plan"])
        self.assertFalse(job["plan"]["feasible"])
        self.assertIn("未判定", job["plan"]["reason"])
        self.assertIn("current_snapshot", job["plan"])

    def test_plan_job_proven_infeasible(self):
        """搜索空间穷尽仍无方案：infeasible（已证无解）。"""
        cfg = sample_config()
        cfg["pdus"] = [
            {"name": "A", "rating": 5000, "outlets": 4},
            {"name": "B", "rating": 3000, "outlets": 4},
        ]
        cfg["servers"] = [
            {"name": "S1", "power": 2000, "connections": [0, 1]},
            {"name": "S2", "power": 2000, "connections": [0, 1]},
        ]
        resp = self.client.post("/api/plan/start", json={**cfg, "max_expanded": 200000})
        self.assertEqual(resp.status_code, 200)
        job = wait_job(self.client, resp.get_json()["job_id"])
        self.assertEqual(job["outcome"], "infeasible")
        self.assertFalse(job["plan"]["feasible"])
        self.assertIn("证明", job["plan"]["reason"])
        self.assertLess(job["expanded"], 200000)

    def test_plan_job_invalid_and_unknown(self):
        """非法配置 400；非法预算 400；未知任务 404。"""
        resp = self.client.post("/api/plan/start", json={"pdus": [], "servers": []})
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/api/plan/start",
                                json={**sample_config(), "max_expanded": 0})
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/api/plan/start",
                                json={**sample_config(), "max_expanded": 10**9})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.client.get("/api/plan/jobs/nope").status_code, 404)
        self.assertEqual(self.client.post("/api/plan/jobs/nope/cancel").status_code, 404)

    def test_plan_job_cancel(self):
        """取消接口：存在的任务返回 200，之后查询应为终态。"""
        resp = self.client.post("/api/plan/start",
                                json={**sample_config(), "max_expanded": 200000})
        job_id = resp.get_json()["job_id"]
        self.assertEqual(
            self.client.post(f"/api/plan/jobs/{job_id}/cancel").status_code, 200
        )
        job = wait_job(self.client, job_id)
        self.assertIn(job["outcome"], ("cancelled", "optimal"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
