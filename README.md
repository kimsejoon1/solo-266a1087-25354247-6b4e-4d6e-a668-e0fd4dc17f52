# PDU 停电检修换线演练台

机柜中一台 PDU 计划停电检修，值班员用本页面规划并演练电源线迁移：在
**不断供、不过载、不超插座、双线始终异 PDU、完工恢复双路** 的约束下，
把选中的待检修 PDU 腾空，并支持逐步演练与插接失败后续排。

## 功能

- 最多 4 台 PDU、4 台服务器；可配置每台 PDU 的额定功率、插座数与已停用插座。
- 服务器支持单线（承担全功率）或双线（两根线平摊功率，必须接不同 PDU）。
- 单选待腾空（停电检修）的 PDU。
- 两种排程目标：
  - **换线次数最少**（anytime 渐进搜索，见下节）；
  - **峰值负载率最低**（Dijkstra，峰值相同取换线更少）。
- 每一步展示动作（拔线/换线/插接）、每台 PDU 的负载、负载率与插座占用，
  并给出拔线后的悬空中间态快照。
- 逐步演练：
  - 拔线 → 模拟插接成功 / 模拟插接失败；
  - 插接失败会停用该插座，从**现场实接状态**（含真实插座编号）重新搜索；
  - 若无安全方案则停在当前接线，禁止继续操作。
- 安全规则（拔线到接回之间同样生效）：
  - 双线服务器至少一根线在线；单线服务器只允许带电直接换线，不允许悬空；
  - 一台服务器的两根线不能落在同一台 PDU；
  - 任一台 PDU 负载不超过额定功率、在用插座不超过物理插座数；
  - 完工时待检修 PDU 无任何电源线，每台双线服务器恢复双路供电。

## 最少换线初排：anytime 渐进搜索

选择“换线次数最少”并点击“生成换线方案”后，后台启动一个搜索任务
（启发式排序的深度优先分支限界），页面每 0.4s 轮询一次进度：

- **找到一条安全方案就先显示**（此时标注“未证最优”），值班员可立即开始演练，
  也可以等搜索继续找更短的方案；每找到一条更短方案，页面自动更新。
- 网页可设置**本轮扩展状态数上限**（默认 200000，最大 1000000），
  并实时查看**实际扩展数**。
- **达到上限即停止搜索**，保留已找到的最短方案，并标明**是否已证最优**。
- 没有候选时区分两种结果：
  - **已证无解**：搜索空间已穷尽，证明不存在安全方案；
  - **未判定**：预算用尽但搜索空间未穷尽，是否有解未知（可增大上限重试）。
- **开始演练即锁定当前方案**：之后后台找到的更短方案只在方案区提示，
  不改变演练中的接线和下一步；重置演练后才可采用新方案。
- 为让值班员来得及观察与介入，搜索开始后的前 4 秒按节奏限速推进
  （之后全速）；该限制只影响推进节奏，不影响结果正确性。
- 说明：渐进搜索目前只覆盖**初排**（所有插座均可按配置使用的首次规划）；
  演练中插接失败的续排与“峰值负载率最低”目标仍走同步接口。

## 目录结构

```
app/
  __init__.py        # Flask 应用与 /api/plan、/api/plan/start、/api/replan 等路由
  planner.py         # 规划引擎：校验、BFS/Dijkstra、anytime 渐进搜索、插座实体化
  wsgi.py            # gunicorn / 本地启动入口
  templates/index.html  # 单页前端（原生 HTML/CSS/JS，无构建依赖）
tests/
  test_planner.py       # 引擎自测（13 个用例）
  test_progressive.py   # anytime 渐进搜索自测（10 个用例）
  test_api.py           # 接口自测（13 个用例）
  test_frontend_lock.mjs# 前端演练锁定自测（node，无浏览器，真实后端）
Dockerfile
docker-compose.yml
requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

健康检查：`GET http://localhost:8000/api/health` → `{"status":"ok"}`。

注意：搜索任务保存在服务进程内存中，容器以 **单进程多线程**
（`--workers 1 --threads 8`）运行，请勿调高 workers，否则轮询可能命中
没有该任务的进程。

## 本地开发运行（无 Docker 时）

```bash
python3 -m venv --without-pip .venv
.venv/bin/python get-pip.py            # 若 venv 内没有 pip
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m flask --app app.wsgi run --port 8000
# 或：.venv/bin/gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8 app.wsgi:app
```

## 自测

```bash
.venv/bin/python -I tests/test_planner.py
.venv/bin/python -I tests/test_progressive.py
.venv/bin/python -I tests/test_api.py
# 前端演练锁定自测（需 node；PYTHON 指向装好依赖的解释器）
PYTHON=.venv/bin/python node tests/test_frontend_lock.mjs
```

## HTTP 接口

### `POST /api/plan`
请求体：
```json
{
  "objective": "moves",
  "target_pdu": 0,
  "pdus": [{"name": "A", "rating": 2000, "outlets": 4, "disabled_outlets": []}],
  "servers": [{"name": "S1", "power": 1000, "connections": [0, 1]}]
}
```
`connections` 为每根电源线所接 PDU 的 0 基序号，`null` 表示悬空；双线两个序号不能相同。
响应 `plan.feasible=false` 表示无安全方案（HTTP 仍为 200），并回传当前接线快照；
输入非法返回 HTTP 400 与错误说明。

### `POST /api/plan/start`
启动“换线次数最少”初排的 anytime 搜索任务。请求体同上，另加：
- `max_expanded`：本轮扩展状态数总上限（1~1000000，默认 200000）。

返回 `{"ok": true, "job_id": "...", "max_expanded": 200000}`；
配置非法同步返回 HTTP 400。

### `GET /api/plan/jobs/<job_id>`
查询任务进度：
```json
{
  "ok": true,
  "job": {
    "status": "searching",
    "outcome": "searching",
    "expanded": 1328,
    "max_expanded": 200000,
    "proven_optimal": false,
    "best_len": 37,
    "plan": { "...": "当前最短方案（结构同 /api/plan）" },
    "error": null
  }
}
```
`outcome` 取值：
- `searching`：搜索中（`plan` 可能已给出当前最短方案）；
- `optimal`：已找到最短方案并**已证最优**；
- `best_effort`：达到扩展上限，保留当前最短方案，**未证最优**；
- `infeasible`：搜索空间穷尽，**已证无解**（`plan` 含当前接线快照）；
- `undetermined`：预算用尽仍无候选，**尚未判定**（`plan` 含当前接线快照）；
- `cancelled` / `error`。

### `POST /api/plan/jobs/<job_id>/cancel`
取消搜索任务（开始新一轮规划或插接失败续排时前端会自动取消旧任务）。

### `POST /api/replan`
插接失败后续排，额外字段：
- `current_connections`：当前每根线的实接 PDU（或 null）；
- `current_outlets`：实接插座 `{线序号: [PDU序号, 插座编号(1基)]}`；
- `extra_disabled`：本次新增停用插座 `[[PDU序号, 插座编号(1基)], ...]`。

停用插座只禁止新插接，已在线的线允许继续占用该插座（不强制拔线）。

