#!/usr/bin/env node
/**
 * 前端演练锁定自测（无浏览器，真实后端）：
 * 启动真实 Flask 服务，抽取 index.html 中的脚本在伪 DOM 下执行，
 * 验证“开始演练锁定方案后，后台找到的更短方案不改变演练中的接线和下一步”。
 *
 * 运行：PYTHON=/path/to/python node tests/test_frontend_lock.mjs
 * （PYTHON 需已安装 requirements.txt 依赖；默认 python3）
 */
import { spawn } from "node:child_process";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const PORT = 8917;
const BASE = `http://127.0.0.1:${PORT}`;
const PYTHON = process.env.PYTHON || "python3";

/* ---------------- 启动真实后端 ---------------- */
const server = spawn(
  PYTHON,
  ["-m", "flask", "--app", "app.wsgi", "run", "--port", String(PORT), "--no-reload"],
  { cwd: ROOT, stdio: ["ignore", "pipe", "pipe"] }
);
server.stderr.on("data", () => {});
server.stdout.on("data", () => {});

async function waitServer() {
  const t0 = Date.now();
  while (Date.now() - t0 < 20000) {
    try {
      const r = await fetch(`${BASE}/api/health`);
      if (r.ok) return;
    } catch {}
    await new Promise((r) => setTimeout(r, 200));
  }
  throw new Error("后端服务启动超时");
}

/* ---------------- 伪 DOM ---------------- */
class FakeClassList {
  constructor() { this.set = new Set(); }
  add(c) { this.set.add(c); }
  remove(c) { this.set.delete(c); }
  contains(c) { return this.set.has(c); }
}
class FakeElement {
  constructor(id) {
    this.id = id;
    this.innerHTML = "";
    this.textContent = "";
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.onclick = null;
    this.dataset = {};
    this.classList = new FakeClassList();
  }
  addEventListener() {}
  scrollIntoView() {}
}
const elements = new Map();
const objectiveRadio = { value: "moves" };
const fakeDocument = {
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, new FakeElement(id));
    return elements.get(id);
  },
  querySelector(sel) {
    if (sel === 'input[name="objective"]:checked') return objectiveRadio;
    return null;
  },
  querySelectorAll() { return []; },
};
const fakeFetch = (url, opts) =>
  fetch(url.startsWith("http") ? url : `${BASE}${url}`, opts);

/* ---------------- 测试驱动（追加到页面脚本同一作用域执行） ---------------- */
const driver = `
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitFor(cond, timeout, label) {
  const t0 = Date.now();
  while (!cond()) {
    if (Date.now() - t0 > timeout) throw new Error("等待超时: " + label);
    await sleep(50);
  }
}
function assert(cond, msg) { if (!cond) throw new Error("断言失败: " + msg); }

// 演示配置：首潜方案 43 步，搜索过程中逐步改进到 4 步
config.target_pdu = 0;
config.pdus = [
  { name: "P0", rating: 1000, outlets: 2, disabled_outlets: [] },
  { name: "P1", rating: 1200, outlets: 2, disabled_outlets: [] },
  { name: "P2", rating: 1000, outlets: 3, disabled_outlets: [] },
  { name: "P3", rating: 1200, outlets: 2, disabled_outlets: [] },
];
config.servers = [
  { name: "S0", power: 600, connections: [1, 0] },
  { name: "S1", power: 800, connections: [2] },
  { name: "S2", power: 600, connections: [3, 1] },
  { name: "S3", power: 400, connections: [0, 2] },
];
document.getElementById("maxExpanded").value = "200000";

await $("btnPlan").onclick();
assert(planJob, "搜索任务应已创建");

// 1) 第一条安全方案出现时搜索应仍在进行，且未证最优
await waitFor(() => plan && plan.feasible, 10000, "第一条方案出现");
const lockedPlan = plan;
const lockedMoves = lockedPlan.move_count;
assert(planJob.status === "searching", "首条方案出现时搜索应仍在进行");
assert(!planJob.proven, "首条方案不应已证最优");
console.log("  [1] 首条方案 " + lockedMoves + " 次换线（未证最优），搜索继续");

// 2) 开始演练即锁定方案；用锁定方案执行一步
$("btnStartDrill").onclick();
assert(drill, "演练应已开始");
assert(plan === lockedPlan, "开练时方案即锁定");
const step0 = lockedPlan.steps[0];
if (step0.action === "move" || step0.action === "unplug") {
  await $("btnUnplug").onclick();
  if (drill.phase === "unplugged") await $("btnPlugOk").onclick();
} else {
  await $("btnPlugOk").onclick();
}
assert(drill.stepIndex === 1, "演练应推进到第 2 步");
console.log("  [2] 演练已锁定该方案并完成第 1 步");

// 3) 等搜索任务结束（期间后台找到了更短方案）
await waitFor(() => planJob.status === "done", 30000, "搜索任务结束");
console.log("  [3] 任务结束: outcome=" + planJob.outcome + " expanded=" + planJob.expanded);

// 4) 关键断言：演练中的方案、接线与下一步均未受后台更短方案影响
assert(plan === lockedPlan, "演练中方案被替换（锁定失效）");
assert(drill.stepIndex === 1, "演练进度被改变");
assert(drill.view === lockedPlan.steps[0].after, "演练视图被改变");
assert(pendingPlan, "应记录到后台找到的更短方案");
assert(pendingPlan.move_count < lockedMoves, "后台方案应更短");
console.log("  [4] 演练仍锁定 " + lockedMoves + " 次方案；后台更短方案 "
  + pendingPlan.move_count + " 次，未影响演练");
const banner = document.getElementById("planBanner").innerHTML;
assert(banner.includes("锁定"), "方案区应显示锁定提示");

// 5) 重置演练后才可采用更短方案
const shorter = pendingPlan;
$("btnResetDrill").onclick();
assert(plan === shorter, "重置演练后应采用更短方案");
assert(plan.move_count < lockedMoves, "新方案应更短");
console.log("  [5] 重置演练后已切换为 " + plan.move_count + " 次更短方案");
`;

/* ---------------- 执行 ---------------- */
async function main() {
  await waitServer();
  const html = readFileSync(join(ROOT, "app/templates/index.html"), "utf8");
  const m = html.match(/<script>([\s\S]*?)<\/script>/);
  if (!m) throw new Error("未找到页面脚本");
  const AsyncFn = Object.getPrototypeOf(async function () {}).constructor;
  const run = new AsyncFn(
    "document", "fetch", "setInterval", "clearInterval", "setTimeout",
    m[1] + "\n" + driver
  );
  await run(fakeDocument, fakeFetch, setInterval, clearInterval, setTimeout);
  console.log("前端演练锁定自测：PASS");
}

main()
  .then(() => { server.kill(); process.exit(0); })
  .catch((err) => {
    console.error("前端演练锁定自测：FAIL");
    console.error(err.message);
    server.kill();
    process.exit(1);
  });
