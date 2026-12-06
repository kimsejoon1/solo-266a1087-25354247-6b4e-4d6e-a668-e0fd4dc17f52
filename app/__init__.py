"""PDU 换线演练 Flask 应用。

路由：
- GET  /                              演练页面
- POST /api/plan                      依据配置生成换线方案（同步，peak 目标/兼容用）
- POST /api/plan/start                启动“最少换线” anytime 初排搜索任务
- GET  /api/plan/jobs/<job_id>        查询搜索任务进度与当前最短方案
- POST /api/plan/jobs/<job_id>/cancel 取消搜索任务
- POST /api/replan                    依据实接状态与新增停用插座续排（插接失败后续排）
- GET  /api/health                    健康检查

初排搜索任务在后台线程中运行，状态保存在本进程内存中：
因此容器必须以单进程（--workers 1）运行，轮询请求才会命中同一任务表。
"""

import threading
import time
import uuid

from flask import Flask, jsonify, render_template, request

from .planner import (
    ValidationError,
    build_plan,
    build_state,
    materialize_plan,
    normalize_budget,
    normalize_config,
    result_envelope,
    search_min_moves_progressive,
    state_safety,
)

# 任务保留时长：结束后 10 分钟清理，运行中最多保留 1 小时。
_JOB_DONE_TTL = 600
_JOB_MAX_AGE = 3600
# 观察窗口与节奏：搜索开始后的前几秒，每收到一次进度事件就短暂停顿。
# 初排搜索的意义在于让值班员“看到第一条方案 -> 决定开练或再等更短方案”，
# 全速搜索在本问题规模下只需零点几秒，值班员根本来不及介入；
# 同时节奏限制也避免后台搜索在单进程内长期占满 GIL、拖慢页面轮询。
_JOB_OBSERVE_SECONDS = 4.0
_JOB_PACE_SLEEP = 0.1


def create_app():
    app = Flask(__name__)
    jobs = {}
    jobs_lock = threading.Lock()

    # ------------------------------------------------------------------
    # 初排搜索任务（最少换线，anytime）
    # ------------------------------------------------------------------

    def prune_jobs(now):
        drop = [
            jid
            for jid, j in jobs.items()
            if now - j["created"] > _JOB_MAX_AGE
            or (j["status"] == "done" and now - j["created"] > _JOB_DONE_TTL)
        ]
        for jid in drop:
            jobs.pop(jid, None)

    def run_plan_job(job, cfg, start):
        """后台线程：驱动 anytime 搜索，把进度写回任务表。"""
        try:
            def should_stop():
                with jobs_lock:
                    return job["cancel"]

            gen = search_min_moves_progressive(
                cfg, start, job["max_expanded"], should_stop=should_stop
            )
            for ev in gen:
                new_plan = None
                if ev["best_changed"] and ev["best"] is not None:
                    states, actions = ev["best"]
                    new_plan = materialize_plan(cfg, start, states, actions)
                    new_plan.update(result_envelope(cfg, "moves", ev["expanded"]))
                    new_plan["feasible"] = True
                terminal_plan = None
                if (
                    ev["done"]
                    and ev["best"] is None
                    and ev["outcome"] in ("infeasible", "undetermined")
                ):
                    terminal_plan = result_envelope(cfg, "moves", ev["expanded"])
                    terminal_plan["feasible"] = False
                    if ev["outcome"] == "infeasible":
                        terminal_plan["reason"] = (
                            f"已穷尽全部可达状态（扩展 {ev['expanded']} 个），"
                            "证明在当前约束下没有安全换线方案"
                        )
                    else:
                        terminal_plan["reason"] = (
                            f"已用尽本轮扩展预算（{ev['expanded']} / "
                            f"{job['max_expanded']}），尚未找到安全方案，是否有解未判定；"
                            "可增大扩展上限后重试"
                        )
                    terminal_plan["current_snapshot"] = materialize_plan(
                        cfg, start, [start], []
                    )["initial"]
                with jobs_lock:
                    if new_plan is not None:
                        job["plan"] = new_plan
                    if terminal_plan is not None:
                        job["plan"] = terminal_plan
                    job["expanded"] = ev["expanded"]
                    job["proven"] = ev["proven"]
                    job["best_len"] = ev["best_len"]
                    job["outcome"] = ev["outcome"]
                    if ev["done"]:
                        job["status"] = "done"  # 与终态字段同一锁内更新，避免中间态
                # 观察窗口内限速推进，让值班员来得及看到并介入；之后全速。
                if time.time() - job["created"] < _JOB_OBSERVE_SECONDS:
                    time.sleep(_JOB_PACE_SLEEP)
                else:
                    time.sleep(0)  # 让出 GIL，保持页面轮询响应
                if ev["done"]:
                    break
        except Exception as exc:  # 引擎异常不应拖垮服务进程
            app.logger.exception("plan job %s failed", job["id"])
            with jobs_lock:
                job["outcome"] = "error"
                job["error"] = f"搜索任务内部错误：{exc}"
                job["status"] = "done"

    @app.post("/api/plan/start")
    def plan_start():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "error": "请求体必须是 JSON 对象"}), 400
        try:
            cfg = normalize_config(payload)
            start = build_state(cfg)
            safe, reason = state_safety(cfg, start)
            if not safe:
                raise ValidationError(f"当前接线不安全，无法规划：{reason}")
            budget = normalize_budget(payload.get("max_expanded"))
        except ValidationError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        job = {
            "id": uuid.uuid4().hex,
            "status": "searching",
            "outcome": "searching",
            "expanded": 0,
            "max_expanded": budget,
            "proven": False,
            "best_len": None,
            "plan": None,
            "error": None,
            "cancel": False,
            "created": time.time(),
        }
        with jobs_lock:
            prune_jobs(time.time())
            jobs[job["id"]] = job
        threading.Thread(
            target=run_plan_job, args=(job, cfg, start), daemon=True
        ).start()
        return jsonify({"ok": True, "job_id": job["id"], "max_expanded": budget})

    @app.get("/api/plan/jobs/<job_id>")
    def plan_job_status(job_id):
        with jobs_lock:
            job = jobs.get(job_id)
            if job is None:
                return jsonify({"ok": False, "error": "搜索任务不存在或已过期"}), 404
            snap = {
                "id": job["id"],
                "status": job["status"],
                "outcome": job["outcome"],
                "expanded": job["expanded"],
                "max_expanded": job["max_expanded"],
                "proven_optimal": job["proven"],
                "best_len": job["best_len"],
                "plan": job["plan"],
                "error": job["error"],
            }
        return jsonify({"ok": True, "job": snap})

    @app.post("/api/plan/jobs/<job_id>/cancel")
    def plan_job_cancel(job_id):
        with jobs_lock:
            job = jobs.get(job_id)
            if job is None:
                return jsonify({"ok": False, "error": "搜索任务不存在或已过期"}), 404
            job["cancel"] = True
        return jsonify({"ok": True})

    # ------------------------------------------------------------------
    # 页面与既有同步接口
    # ------------------------------------------------------------------

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/health")
    def health():
        return jsonify({"status": "ok"})

    @app.post("/api/plan")
    def plan():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "error": "请求体必须是 JSON 对象"}), 400
        objective = payload.get("objective", "moves")
        try:
            result = build_plan(payload, objective=objective)
        except ValidationError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "plan": result})

    @app.post("/api/replan")
    def replan():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "error": "请求体必须是 JSON 对象"}), 400
        config = payload.get("config")
        current = payload.get("current_connections")
        extra_disabled = payload.get("extra_disabled", []) or []
        current_outlets = payload.get("current_outlets")
        objective = payload.get("objective", "moves")
        if not isinstance(config, dict):
            return jsonify({"ok": False, "error": "缺少原始配置 config"}), 400
        if not isinstance(current, list):
            return jsonify({"ok": False, "error": "缺少当前接线 current_connections"}), 400
        try:
            result = build_plan(
                config,
                objective=objective,
                current_connections=current,
                extra_disabled=extra_disabled,
                current_outlets=current_outlets,
            )
        except ValidationError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "plan": result})

    return app


app = create_app()
