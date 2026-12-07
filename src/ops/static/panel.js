const STATE_LABEL = {
  checking: "检查中",
  unknown: "状态未知",
  tmux: "运行中",
  unmanaged: "未托管",
  stopped: "已停止",
  up: "通",
  down: "不通",
  partial: "部分就绪",
  busy: "任务占用",
};

const REMOTE_ACTION_LABEL = {restart: "重启",
  start: "启动",
  stop: "停止",
  "stop-all": "停止全部",
  "stand-enter": "站立 Enter",
};

let selectedLayer = "brain";
let selected = "master";
const serviceOperations = new Map();
let snapshot = JSON.parse(document.getElementById("initial-services").textContent);
let logToken = 0;
let logAbort = null;
const statusInFlight = new Set();
let overviewInFlight = false;
let activeLogRequest = "";
let logPath = "";
let reviewWasReady = null;
let reviewOpened = false;
let brainOverview = {};
let renderedLog = "";

const TASK_STATE = {running: "执行中", verifying: "核验中", succeeded: "已完成", failed: "已失败",
  cancelled: "已取消", cancelling: "取消确认中", paused: "已暂停", waiting_human: "等待人工处理",
  recovery_required: "待恢复"};

function $(id) {
  return document.getElementById(id);
}

function layerItems() {
  const items = snapshot[selectedLayer] || [];
  return selectedLayer === "environment" ? items.filter((item) => item.id === "simple_o7") : items;
}

function logItems() {
  return layerItems();
}

function ensureSelection() {
  const items = logItems();
  if (!items.some((item) => item.id === selected)) {
    selected = items[0]?.id || "";
    logPath = "";
  }
}

function currentItem() {
  return logItems().find((item) => item.id === selected);
}

function selectLayer(layer) {
  selectedLayer = layer;
  if (layer === "brain") {
    selected = "master";
  }
  ensureSelection();
  logPath = "";
  document.querySelectorAll(".layer").forEach((button) => {
    button.classList.toggle("active", button.dataset.layer === layer);
  });
  render(true);
  showLogPlaceholder();
  loadLogs(true);
  refresh();
}

function selectService(id) {
  if (!logItems().some((item) => item.id === id)) return;
  if (selected === id) {
    loadLogs(true);
    return;
  }
  selected = id;
  logPath = "";
  markActive();
  showLogPlaceholder();
  loadLogs(true);
}

function dots(items, targetId) {
  const host = $(targetId);
  host.innerHTML = "";
  items.forEach((item) => {
    const dot = document.createElement("span");
    dot.className = `dot ${item.state}`;
    dot.title = `${item.name} ${STATE_LABEL[item.state] || item.state}`;
    host.appendChild(dot);
  });
}

function escapeHtml(value) {
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function healthLine(item) {
  if (item.id === "master") {
    if (brainOverview.errors?.health) return "大脑健康接口不可达";
    const health = brainOverview.health;
    if (health) return health.ready && health.state === "healthy" ? "大脑已就绪" : "大脑尚未就绪";
  }
  const health = item.health || {};
  const latency = health.latency_ms != null ? `${health.latency_ms}ms` : "";
  return [health.detail, latency].filter(Boolean).join(" · ");
}

function vlaModelSummary(runtime, operation = "open_fridge") {
  const prefix = operation === "grasp_cola" ? "抓可乐模型" : "开冰箱模型";
  const prep = runtime.preparation;
  if (!prep || prep.startup_state === "unavailable") return `${prefix}：未取得准备状态`;
  if (prep.enabled !== true) return `${prefix}：未启用提前准备`;
  const model = prep.operations?.[operation];
  if (!model) return `${prefix}：未取得准备状态`;
  if (model.warm_ready === true && model.state === "ready") return `${prefix}：已就绪`;
  const camera = model.camera_validation;
  if (model.state === "checking" && model.warmup_receipt && camera?.valid === false) {
    const span = Number.isFinite(camera.observed_span_sec) ? camera.observed_span_sec.toFixed(1) : "?";
    const window = Number.isFinite(camera.window_sec) ? camera.window_sec.toFixed(1) : "?";
    const freshness = camera.fresh === false ? "，当前图像不新鲜" : "";
    return `${prefix}：模型已预热；相机连续检查未通过（${span}/${window} 秒${freshness}）`;
  }
  const labels = {cold: "未准备", checking: "检查中", loading: "加载中", warming: "预热中",
    ready: "已就绪", busy: "当前任务使用中，不能接新动作", invalidated: "需重新准备", failed: "准备失败", stopping: "停止中"};
  return `${prefix}：${labels[model.state] || "未知"}${model.last_error ? " · " + model.last_error : ""}`;
}

function vlaComponentLines(item) {
  const runtime = item.health?.runtime;
  if (!runtime) return ["组件状态尚未核验"];
  const states = {running: "运行中", stopped: "已停止", unknown: "未知", present: "进程在，端口未开", initializing: "初始化中", recovering: "恢复中", blocked: "恢复受阻"};
  const http = runtime.http || {};
  const camera = runtime.camera || {};
  const o6 = runtime.o6 || {};
  const readiness = (part) => part.ready === true ? "检查通过" : part.ready === false ? "未就绪" : "就绪情况未知";
  const frameSummary = camera.frames_verified ? "检查时三路均有新鲜帧"
    : Object.keys(camera.streams || {}).length ? "三路未全部通过，见分路状态" : "尚未核验当前出帧";
  const lines = [
    `HTTP：${states[http.state] || "未知"} · ${readiness(http)}`,
    `实例管理：${http.managed === true ? "已识别为官方启动器实例（手动或面板启动）" : http.managed === false ? "外部实例，未托管" : "归属未核清"}`,
    `相机：${states[camera.state] || "未知"} · ${frameSummary}${camera.reason ? " · " + camera.reason : ""}`,
  ];
  if (typeof camera.managed === "boolean") lines.push(`采集管理：${camera.managed ? "VLA 统一管理" : "已识别外部启动的采集服务"}`);
  for (const [key, label] of [["ego_view", "头部"], ["left_wrist", "左腕"], ["right_wrist", "右腕"]]) {
    const frame = camera.streams?.[key];
    if (!frame || Object.keys(frame).length === 0) {
      lines.push(`${label}：帧状态未知`);
      continue;
    }
    const fps = Number.isFinite(frame.fps) ? ` · ${frame.fps.toFixed(1)} FPS` : "";
    const age = Number.isFinite(frame.age_ms) ? ` · 采集年龄 ${Math.round(frame.age_ms)} ms` : "";
    lines.push(`${label}：${frame.ready === true ? "检查时帧新鲜" : frame.ready === false ? "无新鲜帧" : "未知"}${fps}${age}${frame.reason ? " · " + frame.reason : ""}`);
  }
  lines.push(`O6：${states[o6.state] || "未知"} · ${readiness(o6)}${o6.reason ? " · " + o6.reason : ""}`);
  const recoveryLine = o6RecoverySummary(o6);
  if (recoveryLine) lines.push(recoveryLine);
  lines.push(vlaModelSummary(runtime));
  lines.push(vlaModelSummary(runtime, "grasp_cola"));
  lines.push(vlaExecutionSummary(runtime));
  lines.push(`停止 HTTP：${http.can_stop === true ? "可请求（执行时再次核验）" : "当前不可停止"}${http.reason ? " · " + http.reason : ""}`);
  if (runtime.observed_at) lines.push(`状态检查时间：${runtime.observed_at}`);
  return lines;
}

function o6FaultSummary(o6 = {}) {
  if (o6.ready === true) return "";
  const fault = o6.feedback_fault || (["stopped", "initializing", "recovering", "blocked"].includes(o6.state) ? o6.last_feedback_fault : null);
  if (!fault || fault.schema !== "fq/o6-feedback-fault/v1") return "";
  const side = {left: "左手", right: "右手"}[fault.side] || "手部";
  const cause = fault.code === "CAN_READ_FAILED"
    ? (fault.errno === 100 ? "CAN 接口断连" : "CAN 读取失败")
    : fault.code === "ENCODER_TIMEOUT" ? "反馈超时" : "反馈故障";
  // A durable fault belongs to its original receiver. It is not proof that
  // the CAN interface is still down, or that a later instance failed likewise.
  return ` · ${o6.state === "running" ? "故障" : "最近故障记录"}：${side}${cause}`;
}

function o6RecoverySummary(o6 = {}) {
  const recovery = o6.recovery;
  if (!recovery || recovery.schema !== "fq/o6-recovery/v1") return "";
  if (recovery.enabled !== true) return "O6 自动恢复：已关闭";
  const labels = {initializing: "初始化中", recovering: "恢复中", blocked: "恢复受阻", stopped: "已停止"};
  let state = recovery.state === "ready" ? (o6.ready === true ? "已就绪" : "待核验") : (labels[recovery.state] || "待核验");
  const reasons = {WAIT_CAN_STABLE: "等待 CAN 稳定", CAN_STABLE_NEW_RECEIVER: "重建接收实例",
    RECOVERY_RATE_LIMIT: "频繁掉线，自动恢复已暂停", RECOVERY_DEADLINE: "等待恢复超时",
    USB_SOURCE_MISMATCH: "USB 设备来源不符", O6_OWNER_UNVERIFIED: "设备归属未核清",
    O6_OTHER_OWNER_PROCESS: "存在其他手部控制进程"};
  const reason = recovery.reason ? (reasons[recovery.reason] || String(recovery.reason).slice(0, 120)) : "";
  const count = Number.isSafeInteger(recovery.restart_count_in_window) && recovery.restart_count_in_window > 0
    ? ` · 窗口内恢复 ${recovery.restart_count_in_window} 次` : "";
  return `O6 自动恢复：${state}${reason ? " · " + reason : ""}${count}`;
}

function vlaExecutionSummary(runtime) {
  const state = runtime.execution_readiness;
  if (!state) return "动作条件：当前接口未提供";
  if (state.checked === false && state.ready == null) return "动作条件：服务启动未检查，执行时核验";
  if (runtime.http?.policy_running === true) return "动作条件：任务执行中";
  if (state.ready === true) return "动作条件：检查通过";
  const labels = {SONIC_NOT_RUNNING_OR_AMBIGUOUS: "SONIC 未运行或实例未核清",
    SONIC_STATE_UNAVAILABLE: "SONIC 状态不可用", DIRECT_O6_NOT_RUNNING: "O6 未运行",
    O6_FEEDBACK_UNAVAILABLE: "O6 反馈不可用"};
  const reasons = (state.blockers || []).slice(0, 3).map(x => labels[x] || String(x).slice(0, 100));
  return `动作条件：${reasons.join("；") || "待核验"}`;
}

function vlaSummaryLines(item) {
  const runtime = item.health?.runtime;
  if (!runtime) return ["状态待核验"];
  const describe = (part = {}) => {
    if (part.state === "stopped") return "已停止";
    if (part.state === "present") return "进程在，端口未开";
    const recovering = {initializing: "初始化中", recovering: "恢复中", blocked: "恢复受阻"};
    if (recovering[part.state]) return recovering[part.state];
    if (part.state !== "running") return "未知";
    return part.ready === true ? "正常" : part.ready === false ? "未就绪" : "运行中 · 待核验";
  };
  const http = runtime.http || {};
  const camera = runtime.camera || {};
  let frames = describe(camera);
  if (camera.state !== "present" && camera.state !== "stopped" && Object.keys(camera.streams || {}).length) {
    frames = camera.frames_verified ? "当前三路有新帧" :
      [["ego_view", "头"], ["left_wrist", "左腕"], ["right_wrist", "右腕"]].map(([key, label]) => {
        const ready = camera.streams[key]?.ready;
        return `${label}${ready === true ? "正常" : ready === false ? "无新帧" : "未知"}`;
      }).join(" · ");
  }
  return [
    `接口：${http.draining ? "停止中" : describe(http)}${http.policy_running ? " · 任务执行中" : ""}`,
    `相机：${frames}`,
    `O6：${describe(runtime.o6)}${o6FaultSummary(runtime.o6)}`,
    ...(o6RecoverySummary(runtime.o6) ? [o6RecoverySummary(runtime.o6)] : []),
    vlaModelSummary(runtime),
    vlaModelSummary(runtime, "grasp_cola"),
    vlaExecutionSummary(runtime),
  ];
}

// 9882 从不通变通时自动弹一次；浏览器拦弹窗就用卡片上的按钮。
function popReviewPage(robot) {
  const dream = robot.find((item) => item.id === "dream");
  if (!dream || !dream.review_url) return;
  const ready = Boolean(dream.review_ok);
  const known = reviewWasReady;
  reviewWasReady = ready;
  if (!ready || known === null || known === true || reviewOpened) return;
  reviewOpened = true;
  const opened = window.open(dream.review_url, "dream-review");
  if (!opened) {
    if (!serviceOperations.get(dream.id)?.pending) {
      showServiceOperation(dream, `9882 审核页已就绪：${dream.review_url}\n浏览器拦住了自动弹窗，点卡片上的「打开 9882」。`);
    }
  }
}

function card(item) {
  const el = document.createElement("article");
  el.className = "card" + (item.id === selected ? " active" : "");
  el.dataset.id = item.id;
  el.dataset.state = item.state;
  el.dataset.review = String(item.review_ok);
  const operation = serviceOperations.get(item.id);
  el.dataset.operation = JSON.stringify(operation || null);
  const entry = item.id === "deploy" || item.id === "feishu" || item.id === "voice";
  el.classList.toggle("entry-card", entry);
  el.classList.toggle("robot-card", item.layer === "robot");
  el.onclick = () => selectService(item.id);
  const port = item.port ? `端口 ${item.port}` : item.id === "gateway" ? "独立管理接口" : "无本地端口";
  const line = healthLine(item);
  el.innerHTML = `
    <div class="card-top">
      <span class="name">${escapeHtml(item.name)}</span>
      <span class="badge ${escapeHtml(item.state)}">${escapeHtml(item.id === "vla" && item.state === "up" ? "完整就绪" : STATE_LABEL[item.state] || item.state)}</span>
    </div>
    <div class="meta">
      ${item.id === "vla" ? `
        <div class="vla-summary">${vlaSummaryLines(item).map((text) => `<div>${escapeHtml(text)}</div>`).join("")}</div>
        <details class="vla-details">
          <summary>详情</summary>
          <div class="vla-components">
            ${item.health?.url ? `<div>${escapeHtml(item.health.url)}</div>` : ""}
            ${vlaComponentLines(item).map((text) => `<div>${escapeHtml(text)}</div>`).join("")}
            ${line ? `<div>${escapeHtml(line)}</div>` : ""}
          </div>
        </details>
      ` : `
      <div>${entry ? "任务入口 · 共用大脑" : escapeHtml(port)}</div>
      ${item.health && item.health.url ? `<div class="detail">${escapeHtml(item.health.url)}</div>` : ""}
      ${item.note ? `<div class="detail">${escapeHtml(item.note)}</div>` : ""}
      <div class="health">${escapeHtml(line)}</div>
      `}
    </div>
  `;
  const actions = document.createElement("div");
  actions.className = "actions";
  let hasActions = false;
  if (item.controllable) {
    const running = item.state !== "stopped";
    if (entry) {
      actions.append(actionButton(running ? "关闭入口" : "开启入口", () => act(item, running ? "stop" : "start"), running));
      if (item.id === "deploy") {
        const link = document.createElement("a");
        const url = new URL(window.location.href);
        url.port = String(item.port);
        url.pathname = "/";
        url.search = "";
        url.hash = "";
        link.onclick = (event) => event.stopPropagation();
        link.href = url.href;
        link.target = "_blank";
        link.rel = "noopener";
        link.className = "service-link";
        link.textContent = "打开网页 ↗";
        actions.append(link);
      }
    } else {
      actions.append(actionButton(running ? "重启" : "启动", () => act(item, running ? "restart" : "start"), running && item.confirm_restart));
      const stop = actionButton("停止", () => act(item, "stop"), true);
      stop.disabled = !running;
      actions.append(stop);
    }
    hasActions = true;
  }
  (item.remote_actions || []).forEach((action) => {
    const label = item.id === "vla" && action === "stop" ? "停止 HTTP" : REMOTE_ACTION_LABEL[action] || action;
    const button = actionButton(label, () => act(item, action), action !== "start");
    if (item.id === "vla" && action === "stop") {
      button.disabled = item.health?.runtime?.http?.can_stop !== true;
      button.title = item.health?.runtime?.http?.reason || "停止前需确认 HTTP 实例及任务状态";
    }
    if (item.id === "vla" && action === "stop-all") {
      const runtime = item.health?.runtime || {};
      const httpStopped = runtime.http?.state === "stopped";
      const nothingLeft = httpStopped && runtime.o6?.state === "stopped";
      button.disabled = nothingLeft || !(httpStopped || runtime.http?.can_stop === true);
      button.title = nothingLeft ? "HTTP 和 O6 都已停止"
        : httpStopped ? "HTTP 已停止；将停止 O6，相机不停"
        : runtime.http?.reason || "停止 HTTP（含两个模型）和 O6，相机不停";
    }
    actions.append(button);
    hasActions = true;
  });
  if (item.review_url) {
    const button = actionButton("打开 9882", () => {
      window.open(item.review_url, "dream-review");
    }, false);
    button.disabled = !item.review_ok;
    button.title = item.review_ok
      ? item.review_url
      : "9882 当前不可达，请检查导航侧审核服务";
    if (!item.review_ok) button.classList.add("disabled");
    actions.append(button);
    hasActions = true;
  }
  if (item.disabled_action) {
    const button = actionButton(item.disabled_action, () => {}, false);
    button.disabled = true;
    button.title = item.disabled_reason || "";
    button.classList.add("disabled");
    actions.append(button);
    hasActions = true;
  }
  if (hasActions) el.appendChild(actions);
  if (operation?.pending) {
    actions.querySelectorAll("button").forEach((button) => { button.disabled = true; });
  }
  const notice = document.createElement("p");
  notice.className = "service-operation-status";
  notice.setAttribute("role", "status");
  notice.setAttribute("aria-live", "polite");
  notice.hidden = !operation?.text;
  notice.textContent = operation?.text || "";
  notice.classList.toggle("error", operation?.error === true);
  el.appendChild(notice);

  if (["checking", "unknown"].includes(item.state)) {
    actions.querySelectorAll("button").forEach((button) => { button.disabled = true; });
  }
  if (item.id === "master") {
    el.classList.add("brain-primary");
    const summary = document.createElement("div");
    summary.className = "brain-summary";
    el.insertBefore(summary, actions);
    updateBrainSummary(el);
  }
  return el;
}

function updateBrainSummary(el) {
  const host = el.querySelector(".brain-summary");
  if (!host) return;
  const task = brainOverview.task || {};
  const profile = brainOverview.profile || {};
  const mode = profile.config?.mode;
  const route = profile.routes?.reception;
  const modeText = mode === "real" ? "真机" : mode === "simulation" ? "仿真" : "未知";
  const unfinished = task.task_id && !["succeeded", "failed", "cancelled", "completed_hand_state_only"].includes(task.state);
  const taskText = brainOverview.errors?.task ? "无法读取任务状态" : task.active || unfinished
    ? `${TASK_STATE[task.state] || task.state || "处理中"} · ${task.task_id || ""}`
    : task.task_id ? `无活动任务 · 上一任务${TASK_STATE[task.state] || task.state || ""}` : "无活动任务";
  host.textContent = `${modeText}${route?.backend === "reception_protocol" ? " · 协议模拟" : route?.backend === "reception_simple" ? " · SIMPLE 物理仿真" : ""} · ${taskText}`;
  if (!brainOverview.health) host.textContent = "正在读取状态…";
  host.title = host.textContent;
  const badge = el.querySelector(".badge");
  if (badge && brainOverview.health) {
    const ready = brainOverview.health.ready && brainOverview.health.state === "healthy";
    badge.textContent = ready ? "已就绪" : "未就绪";
    badge.className = `badge ${ready ? "up" : "down"}`;
  }
}

function tab(item) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "tab" + (item.id === selected ? " active" : "");
  button.dataset.id = item.id;
  button.textContent = item.name;
  button.onclick = () => selectService(item.id);
  return button;
}

function actionButton(label, fn, danger) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = label;
  if (danger) button.className = "danger";
  button.onclick = (event) => {
    event.stopPropagation();
    fn();
  };
  return button;
}

function markActive() {
  document.querySelectorAll(".card").forEach((el) => {
    el.classList.toggle("active", el.dataset.id === selected);
  });
  document.querySelectorAll(".tab").forEach((el) => {
    el.classList.toggle("active", el.dataset.id === selected);
  });
  const current = currentItem();
  $("log-title").textContent = current ? `${current.name} 日志` : "运行日志";
  $("log-meta").textContent = logPath;
}

function showLogPlaceholder() {
  const log = $("log");
  log.classList.remove("error");
  log.classList.add("loading");
  log.textContent = "加载中…";
  renderedLog = "";
}

function patchCard(el, item) {
  // State changes also change the entry toggle and remote review button.
  if (item.id === "vla" || el.dataset.state !== item.state || el.dataset.review !== String(item.review_ok)
      || el.dataset.operation !== JSON.stringify(serviceOperations.get(item.id) || null)) {
    const scrollTop = el.querySelector(".meta")?.scrollTop || 0;
    const expanded = el.querySelector(".vla-details")?.open || false;
    const replacement = card(item);
    el.replaceWith(replacement);
    const disclosure = replacement.querySelector(".vla-details");
    if (disclosure) disclosure.open = expanded;
    const details = replacement.querySelector(".meta");
    if (details) details.scrollTop = scrollTop;
    return;
  }
  el.classList.toggle("active", item.id === selected);
  const badge = el.querySelector(".badge");
  if (badge) {
    badge.className = `badge ${item.state}`;
    badge.textContent = STATE_LABEL[item.state] || item.state;
  }
  const health = el.querySelector(".health");
  if (health) health.textContent = healthLine(item);
  if (item.id === "master") updateBrainSummary(el);
}

function render(full) {
  const items = layerItems();
  const environment = selectedLayer === "environment";
  const brain = selectedLayer === "brain";
  const monitor = selectedLayer === "monitor";
  $("layer-title").textContent = {brain: "大脑层", environment: "运行环境", robot: "真机层", monitor: "检测层"}[selectedLayer];
  $("layer-count").textContent = monitor ? "大脑服务器资源 · 服务器到真机链路 · 真机负载与 SONIC" : brain ? `1 个大脑 · ${items.filter((item) => item.id !== "master").length} 个输入通道` : `${items.length} 个${environment ? "仿真" : "真机"}服务`;
  $("layer-hint").textContent = {
    brain: "点击上方卡片查看对应服务的运行日志。",
    environment: "选择 SIMPLE 仿真或真机，应用后到任务网页开始测试。",
    robot: "VLA 启动：SSH 后同时准备接口（含两个模型加载）、相机和 O6，在运行的直接复用。停止 HTTP 保留相机和 O6；停止全部再停 O6，相机不停。导航与网关独立管理。",
    monitor: "服务器上的常驻服务实时采集，只读，不参与任何判断；数据存在服务器 logs/<日期>/server/、link/ 和 robot/。",
  }[selectedLayer];
  document.querySelector(".workspace").classList.toggle("environment", environment);
  document.querySelector(".workspace").classList.toggle("monitor", monitor);
  $("execution-settings").hidden = !environment;
  $("services-title").hidden = !environment;
  $("tabs").hidden = brain || environment || monitor;
  document.querySelector(".workspace").classList.toggle("brain", brain);
  $("layer-hint").hidden = brain;
  $("server-panel").hidden = !monitor;
  $("link-panel").hidden = !monitor;
  $("robot-panel").hidden = !monitor;
  renderCards($("cards"), items, full);
  $("log-pin").hidden = true;
  $("log-pin").textContent = "";
  const tabs = $("tabs");
  const logs = logItems();
  const tabIds = logs.map((item) => item.id).join(",");
  if (full || tabs.dataset.ids !== tabIds) {
    tabs.replaceChildren(...logs.map(tab));
    tabs.dataset.ids = tabIds;
  }
  markActive();
  dots(snapshot.brain || [], "brain-dots");
  dots((snapshot.environment || []).filter((item) => item.id === "simple_o7"), "environment-dots");
  dots(snapshot.robot || [], "robot-dots");
  renderMonitorDots();
}

function renderCards(cards, items, full) {
  const ids = items.map((item) => item.id).join(",");
  const needFull =
    full ||
    cards.dataset.layer !== selectedLayer ||
    cards.dataset.ids !== ids ||
    cards.childElementCount !== items.length;
  if (needFull) {
    cards.replaceChildren(...items.map(card));
    cards.dataset.layer = selectedLayer;
    cards.dataset.ids = ids;
  } else {
    items.forEach((item) => {
      const el = cards.querySelector(`[data-id="${item.id}"]`);
      if (el) patchCard(el, item);
    });
  }
}

function stickToBottom(node) {
  return node.scrollHeight - node.scrollTop - node.clientHeight < 48;
}

function showServiceOperation(item, text, error = false, pending = false) {
  serviceOperations.set(item.id, {text, error, pending});
  const host = $("cards")?.querySelector?.(`[data-id="${item.id}"]`);
  const latest = Object.values(snapshot).flat().find((row) => row.id === item.id) || item;
  if (host) patchCard(host, latest);
}

async function act(item, action) {
  if (serviceOperations.get(item.id)?.pending) return;
  if (action === "restart" && item.confirm_restart) {
    const ok = window.confirm(
      "重启大脑会中断当前进程和正在处理的任务。确定继续？"
    );
    if (!ok) return;
  }
  if (action === "start" && item.confirm_start) {
    const ok = window.confirm(
      item.confirm_start_message || "确定启动该真机服务？"
    );
    if (!ok) return;
  }
  if (action === "stop" && item.confirm_stop) {
    const ok = window.confirm(
      item.confirm_stop_message || "确定停止该真机服务？"
    );
    if (!ok) return;
  }
  const extraConfirm = (item.action_confirms || {})[action];
  if (extraConfirm) {
    if (!window.confirm(extraConfirm)) return;
  }
  if (selectedLayer !== "brain") selectService(item.id);
  const progress =
    item.id === "dream" && action === "start"
      ? "已收到启动。脚本会跑在导航机 tmux g1_panel_oneclick 里：preflight → READY → SONIC / DREAM / VLA HTTP。出现两次 Enter 提示后必须 10 分钟内按完，否则脚本会锁定导航退出。"
      : item.id === "dream" && action === "stand-enter"
        ? "已向导航机 adapter 窗口发 1 个 Enter，等它回显 …"
      : item.id === "dream" && action === "stop"
        ? "已收到停止。正在关闭 NAV 工作流，保留网关和 NX SONIC …"
        : item.id === "vla" && action === "start"
          ? "已收到启动。正在准备相机、O6 和接口，并等待已启用的开门模型就绪 …"
          : item.id === "vla" && action === "stop"
            ? "已收到停止。正在确认 VLA 接口和已启用的模型服务退出；相机和 O6 保留运行 …"
            : item.id === "vla" && action === "stop-all"
              ? "已收到停止全部。VLA 接口先停止接任务，再停 O6，最后关闭接口（两个模型随之卸载）；相机保留运行 …"
              : `正在${{start: "启动", stop: "停止", restart: "重启"}[action] || action} ${item.name} …`;
  showServiceOperation(item, progress, false, true);
  let text = "", failed = false;
  try {
    const timeout = item.remote_control || item.id === "vla" ? 620000 : 45000;
    const response = await fetch(`/api/services/${item.id}/${action}`, {
      method: "POST", signal: AbortSignal.timeout(timeout),
    });
    const payload = await response.json();
    if (!response.ok || payload.ok === false || item.id === "vla" && payload.confirmed !== true) {
      text = payload.error || "操作失败";
      failed = true;
    } else if (item.id === "vla") {
      text = payload.message || "启停结果已核验，请查看组件状态。";
    } else {
      text = `${item.name}：${{start: "启动", stop: "停止", restart: "重启"}[action] || REMOTE_ACTION_LABEL[action] || action}操作已完成。`;
    }
  } catch (error) {
    const reason = ["AbortError", "TimeoutError"].includes(error?.name) ? "请求超时" : String(error);
    text = `${reason}；操作结果未确认。请核对本卡片状态和日志；不会自动重发。`;
    failed = true;
  } finally {
    showServiceOperation(item, text, failed, false);
    refresh();
    loadLogs(true);
  }
}

async function loadLogs(reset) {
  const current = currentItem();
  if (!current) return;
  if (!reset && activeLogRequest === current.id) return;
  activeLogRequest = current.id;
  const token = ++logToken;
  if (logAbort) logAbort.abort();
  logAbort = new AbortController();
  const controller = logAbort;
  const deadline = setTimeout(() => controller.abort(), 5000);
  const log = $("log");
  const stick = !reset && stickToBottom(log);
  try {
    const params = new URLSearchParams({lines: "8000"});
    const logs = await fetch(
      `/api/services/${encodeURIComponent(current.id)}/logs?${params}`,
      { signal: controller.signal, cache: "no-store" }
    );
    const body = await logs.json();
    if (!logs.ok) throw new Error(body.error || "日志读取失败");
    if (token !== logToken || body.id !== selected) return;
    log.classList.remove("error", "loading");
    const signature = JSON.stringify([current.id, body.text]);
    if (signature !== renderedLog) {
      const scroll = log.scrollTop;
      const horizontalScroll = log.scrollLeft;
      log.textContent = (body.text || "暂无日志").replace(/\x1b\[[0-?]*[ -/]*[@-~]/g, "");
      renderedLog = signature;
      if (!reset && !stick) log.scrollTop = scroll;
      log.scrollLeft = reset ? 0 : horizontalScroll;
    }
    logPath = body.path || "";
    $("log-meta").textContent = logPath;
    if (reset || stick) log.scrollTop = log.scrollHeight;
  } catch (error) {
    if (token !== logToken) return;
    log.classList.remove("loading");
    renderedLog = "";
    log.textContent = error.name === "AbortError" ? "日志读取超时，正在重试…" : String(error);
    log.classList.add("error");
  } finally {
    clearTimeout(deadline);
    if (token === logToken) activeLogRequest = "";
  }
}

async function refreshLayer(layer) {
  if (statusInFlight.has(layer)) return;
  statusInFlight.add(layer);
  try {
    const response = await fetch(`/api/status?layer=${layer}&view=panel`, {signal: AbortSignal.timeout(15000)});
    if (!response.ok) throw new Error("服务状态读取失败");
    const data = await response.json();
    snapshot[layer] = data[layer];
    if (layer === "robot") popReviewPage(data.robot || []);
  } catch (error) {
    snapshot[layer] = (snapshot[layer] || []).map((item) => ({...item,
      state: "unknown", health: {ok: null, detail: "状态读取失败"}}));
  } finally {
    statusInFlight.delete(layer);
    render(false);
  }
}

async function refreshOverview() {
  if (overviewInFlight) return;
  overviewInFlight = true;
  try {
    const response = await fetch("/api/brain/overview", {signal: AbortSignal.timeout(5000)});
    if (!response.ok) throw new Error("大脑状态读取失败");
    brainOverview = await response.json();
  } catch (error) {
    brainOverview = {errors: {health: true, task: true},
      alert: {level: "ERROR", message: "无法读取大脑当前状态"}};
  } finally {
    overviewInFlight = false;
    render(false);
  }
}

function refresh() {
  // Each layer completes independently. Logs never wait for health checks.
  if (selectedLayer !== "monitor") refreshLayer(selectedLayer);
  for (const layer of ["brain", "environment", "robot"]) {
    if (layer !== selectedLayer) refreshLayer(layer);
  }
  refreshOverview();
}

// Historical diagnostics are an explicit read, independent of live log polling.
function installDiagnosticSearch() {
  const form = $("diagnostic-form");
  if (!form) return;
  let result = null;
  let pending = false;
  let revision = 0;
  const output = $("diagnostic-results"), status = $("diagnostic-status");
  const download = $("diagnostic-export"), submit = $("diagnostic-submit");
  form.addEventListener("input", () => { revision++; result = null; download.disabled = true; });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (pending) return;
    const params = new URLSearchParams();
    for (const [key, id] of [["task_id", "diagnostic-task"], ["command_id", "diagnostic-command"],
      ["request_id", "diagnostic-request"], ["date_from", "diagnostic-from"], ["date_to", "diagnostic-to"]]) {
      const value = $(id).value.trim();
      if (value) params.set(key, value);
    }
    if (!params.size) { status.textContent = "请填写任务、命令、请求 ID 或日期范围。"; return; }
    params.set("limit", "500");
    pending = true; result = null; submit.disabled = true; download.disabled = true;
    const requestedRevision = revision;
    status.textContent = "正在只读检索历史记录…";
    output.textContent = "";
    const controller = new AbortController();
    const deadline = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(`/api/brain/diagnostics?${params}`, {cache: "no-store", signal: controller.signal});
      const body = await response.json();
      if (!response.ok) throw new Error(body.error || "诊断查询失败");
      if (requestedRevision !== revision) { status.textContent = "查询条件已变化，请重新查询。"; return; }
      result = body;
      const coverage = body.coverage || {};
      const missing = (body.missing_evidence || []).map(item => item.service).join("、");
      status.textContent = `找到 ${coverage.returned || 0} 条记录` +
        (coverage.incomplete ? "；扫描不完整，请查看限制。" : "；在本次扫描范围内查询完成。") +
        (missing ? ` 缺少匹配对端证据：${missing}。` : "") + " 这是历史证据，不是当前状态。";
      output.textContent = JSON.stringify({coverage, missing_evidence: body.missing_evidence,
        peer_evidence: body.peer_evidence, records: body.records, startup_sources: body.startup_sources}, null, 2);
      download.disabled = false;
    } catch (error) {
      status.textContent = error.name === "AbortError" ? "诊断查询超时，可缩小日期范围后重试。" : String(error);
    } finally {
      clearTimeout(deadline); pending = false; submit.disabled = false;
    }
  });
  download.addEventListener("click", () => {
    if (!result) return;
    // Export exactly the reviewed result; do not silently re-query changing logs.
    const url = URL.createObjectURL(new Blob([JSON.stringify(result, null, 2)], {type: "application/json"}));
    const anchor = document.createElement("a");
    anchor.href = url; anchor.download = "brain-diagnostics.json"; anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
}
function renderRobotReport(view) {
  const report = view.report || {};
  const statuses = {registered: "已登记", recording_disabled: "未启用录制", starting: "录制启动中",
    recording: "正在录制", finishing: "正在收尾", complete: "报告已生成", partial: "报告不完整", interrupted: "录制已中断"};
  const status = report.status || report.state;
  let message = status ? (statuses[status] || `报告状态：${status}`)
    : !view.enabled ? "任务诊断未启用"
      : view.tracking === "not_tracked" ? "该任务尚无诊断关联"
        : view.tracking === "not_recorded" ? "任务结束前未启动录制，未补录历史任务"
        : view.refreshing ? "正在读取网关已有摘要" : "尚未取得报告";
  if (view.refreshing) message += "；正在刷新（仅读取）";
  if (view.error) message += `；查询异常 ${view.error.code || ""}：${view.error.message || "未提供原因"}`;
  if (view.report && view.error) message += "；以下保留该任务的缓存报告";
  $("robot-report-status").textContent = message;
  const quality = report.quality || report.coverage || {};
  const missing = [...(view.incomplete_reasons || []), ...(report.missing_evidence || []), ...(quality.missing_evidence || [])];
  for (const part of ["capture", "analysis", "archive"]) {
    if (Array.isArray(quality[part]?.missing_evidence)) missing.push(...quality[part].missing_evidence.map(x => `${part}: ${x}`));
  }
  const loss = quality.loss_visibility;
  $("robot-report-summary").textContent = `任务：${view.task_id} · 录制关联：${view.run_id || "未取得"}` +
    (view.dropped_events ? ` · 未送达诊断事件：${view.dropped_events}` : "") +
    (missing.length ? ` · 缺失证据：${[...new Set(missing)].join("；")}` : "") +
    (quality.analysis?.state ? ` · 分析状态：${quality.analysis.state}` : "") +
    (loss ? ` · 丢失可见性：${loss === "unknown" ? "未知" : loss}` : "");
  const format = value => {
    const text = JSON.stringify(value, null, 2);
    return text.length > 16000 ? text.slice(0, 16000) + "\n…（展示已截断）" : text;
  };
  $("robot-report-quality").textContent = format({quality, missing_evidence: missing, limitations: report.limitations || []});
  $("robot-report-evidence").textContent = format((report.evidence_refs || []).map(ref => ({
    evidence_id: ref.evidence_id, kind: ref.kind, source: ref.source,
    availability: ref.available === true ? "对端标记可用" : ref.available === false ? "对端标记不可用" : "未知",
    reference: ref.reference,
  })));
  $("robot-report-metadata").textContent = format({task_id: view.task_id, run_id: view.run_id,
    tracking: view.tracking, cache_updated_at: view.updated_at, generated_at: report.generated_at,
    window: report.window, versions: report.versions || "未提供", read_only: true, task_authority: false});
  const findings = $("robot-report-findings");
  findings.replaceChildren();
  for (const [assessment, title] of [["confirmed", "已确认事实"], ["suspected", "疑似原因"], ["unknown", "尚未核清"]]) {
    const items = (report.findings || []).filter(item => (item.assessment || "unknown") === assessment);
    const heading = document.createElement("h4"), list = document.createElement("ul");
    heading.textContent = title;
    for (const item of items) {
      const line = document.createElement("li");
      line.textContent = `${item.code || ""} ${item.message || ""}` +
        (item.evidence_ids?.length ? `（证据：${item.evidence_ids.join("、")}）` : "");
      list.appendChild(line);
    }
    if (!items.length) { const line = document.createElement("li"); line.textContent = "暂无记录"; list.appendChild(line); }
    findings.appendChild(heading); findings.appendChild(list);
  }
}

function installRobotReport() {
  const form = $("robot-report-form");
  if (!form) return;
  let revision = 0, pending = false, controller = null;
  const task = $("robot-report-task"), query = $("robot-report-query"), refresh = $("robot-report-refresh");
  const status = $("robot-report-status");
  task.addEventListener("input", () => {
    revision++; controller?.abort(); pending = false; query.disabled = false; refresh.disabled = false;
    status.textContent = "任务 ID 已变化，请重新查询。";
    for (const id of ["robot-report-summary", "robot-report-quality", "robot-report-evidence", "robot-report-metadata"]) $(id).textContent = "";
    $("robot-report-findings").replaceChildren();
  });
  async function read(refreshRequested) {
    if (pending) return;
    const taskId = task.value.trim();
    if (!/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(taskId)) {
      status.textContent = "请填写完整的原任务 ID。"; return;
    }
    pending = true; query.disabled = true; refresh.disabled = true;
    const token = ++revision;
    controller = new AbortController();
    const active = controller;
    const deadline = setTimeout(() => active.abort(), 12000);
    status.textContent = refreshRequested ? "正在查询网关已有摘要…" : "正在读取该任务缓存…";
    try {
      for (let attempt = 0; attempt < 6; attempt++) {
        if (token !== revision) return;
        const params = new URLSearchParams({task_id: taskId, refresh: attempt === 0 && refreshRequested ? "1" : "0"});
        const response = await fetch(`/api/brain/task_diagnostics?${params}`, {method: "GET", cache: "no-store", signal: active.signal});
        const body = await response.json();
        if (token !== revision) return;
        if (body.task_id !== taskId || (body.report?.task_id && body.report.task_id !== taskId)) {
          throw new Error("报告身份不匹配，未展示其他任务的诊断。");
        }
        renderRobotReport(body);
        if (!body.refreshing || !response.ok) return;
        if (attempt < 5) await new Promise(resolve => setTimeout(resolve, 1000));
      }
      status.textContent += "；仍在读取，可稍后查询缓存。";
    } catch (error) {
      if (token !== revision) return;
      status.textContent = error.name === "AbortError" ? "诊断摘要读取超时，请稍后重试。" : String(error);
    } finally {
      clearTimeout(deadline);
      if (token === revision) { pending = false; query.disabled = false; refresh.disabled = false; }
    }
  }
  form.addEventListener("submit", event => { event.preventDefault(); read(false); });
  refresh.addEventListener("click", () => read(true));
}

installDiagnosticSearch();
installRobotReport();

document.querySelectorAll(".layer").forEach((button) => {
  button.onclick = () => selectLayer(button.dataset.layer);
});

// Brain-server resource strip (ops.server_monitor). Display only; it gates nothing.
let serverInFlight = false;
const SERVER_STATE = {ok: ["预留线程空闲", "up"], busy: ["预留线程偏忙", "partial"], full: ["预留线程很忙", "down"],
  starting: ["启动中", "busy"]};
const SERVER_OWNER = {ours: "我们", other: "其他人", system: "系统", rest: ""};

function serverPct(value) {
  return value === null || value === undefined ? "—" : `${Math.round(value)}%`;
}

function renderServerCharts(data) {
  const layout = data.layout || {};
  const reserved = new Set(layout.reserved_list || []);
  const slow = new Set(layout.slow_list || []);
  const per = data.cpu?.per_cpu || [];
  const y = (v) => (100 - Math.min(Math.max(v, 0), 100)).toFixed(1);
  // One bar per CPU thread, in three groups: reserved for VLA, other fast threads, slow threads.
  const kindOf = (i) => (reserved.has(i) ? "reserved" : slow.has(i) ? "slow" : "fast");
  const gap = 14;
  const groups = per.length ? new Set(per.map((_, i) => kindOf(i))).size : 1;
  const width = (600 - gap * (groups - 1)) / Math.max(per.length, 1);
  const bars = [
    svgEl("line", {x1: 0, x2: 600, y1: y(data.busy_mark), y2: y(data.busy_mark), class: "ref spike"}),
    svgEl("line", {x1: 0, x2: 600, y1: y(data.full_mark), y2: y(data.full_mark), class: "ref cutoff"}),
  ];
  let offset = 0;
  per.forEach((v, i) => {
    if (i && kindOf(i) !== kindOf(i - 1)) offset += gap;
    const rect = svgEl("rect", {x: (offset + i * width + 1).toFixed(1), width: Math.max(width - 2, 1).toFixed(1),
      y: y(v), height: (100 - y(v)).toFixed(1), class: `bar ${kindOf(i)}`});
    const title = document.createElementNS(SVG_NS, "title");
    title.textContent = `线程 ${i}：${Math.round(v)}%`;
    rect.append(title);
    bars.push(rect);
  });
  $("server-threads-chart").replaceChildren(...bars);
  $("server-threads-legend").textContent = `每个线程现在的忙碌程度（共 ${layout.threads ?? "?"} 个线程，${layout.cores ?? "?"} 个物理核）· ` +
    `左起：蓝 = 预留给 VLA 的线程 ${layout.reserved || "未设置"}，灰 = 其余快线程，深灰 = 慢线程 ${layout.slow || "无"} · 图顶 = 100%`;
  const x = (t) => (600 + (t / 600) * 600).toFixed(1);
  const cpuParts = [
    svgEl("line", {x1: 0, x2: 600, y1: y(data.busy_mark), y2: y(data.busy_mark), class: "ref spike"}),
    svgEl("line", {x1: 0, x2: 600, y1: y(data.full_mark), y2: y(data.full_mark), class: "ref cutoff"}),
  ];
  let total = "", res = "";
  (data.series || []).forEach(([t, all, r]) => {
    if (all !== null) total += `${total ? "L" : "M"}${x(t)} ${y(all)}`;
    if (r !== null) res += `${res ? "L" : "M"}${x(t)} ${y(r)}`;
  });
  if (total) cpuParts.push(svgEl("path", {d: total, class: "rtt alt"}));
  if (res) cpuParts.push(svgEl("path", {d: res, class: "rtt"}));
  $("server-cpu-chart").replaceChildren(...cpuParts);
  const w = data.window || {};
  $("server-cpu-legend").textContent = `CPU 忙碌程度，最近 10 分钟 · 蓝线 = 预留线程（平均 ${serverPct(w.reserved_avg)}，最高 ${serverPct(w.reserved_max)}）· ` +
    `紫线 = 全部线程（平均 ${serverPct(w.cpu_avg)}，最高 ${serverPct(w.cpu_max)}）· 黄 / 红虚线 = ${data.busy_mark}% / ${data.full_mark}%，只用于显示颜色`;
  const gpuParts = [];
  let util = "", mem = "";
  (data.gpu_series || []).forEach(([t, u, m]) => {
    if (u !== null) util += `${util ? "L" : "M"}${x(t)} ${y(u)}`;
    if (m !== null) mem += `${mem ? "L" : "M"}${x(t)} ${y(m)}`;
  });
  if (mem) gpuParts.push(svgEl("path", {d: mem, class: "rtt alt"}));
  if (util) gpuParts.push(svgEl("path", {d: util, class: "rtt"}));
  $("server-gpu-chart").replaceChildren(...gpuParts);
  $("server-gpu-legend").textContent = `GPU，最近 10 分钟 · 蓝线 = 使用率（平均 ${serverPct(w.gpu_avg)}，最高 ${serverPct(w.gpu_max)}）· 紫线 = 显存占用比例 · 图顶 = 100%`;
}

function renderServerGroups(groups) {
  const head = document.createElement("tr");
  for (const name of ["进程", "归属", "CPU（核）", "显存", "可以使用的线程", "能用预留线程"]) {
    const th = document.createElement("th");
    th.textContent = name;
    head.append(th);
  }
  const rows = groups.map((g) => {
    const tr = document.createElement("tr");
    const rest = g.owner === "rest";
    const cells = [
      [g.label + (g.procs > 1 && !rest ? `（${g.procs} 个进程）` : ""), "th"],
      [SERVER_OWNER[g.owner] ?? g.owner, "td"],
      [g.cores.toFixed(1), "td"],
      [g.gpu_mb >= 100 ? `${(g.gpu_mb / 1024).toFixed(1)} GB` : g.gpu_mb ? `${g.gpu_mb} MB` : "—", "td"],
      [g.allowed || "—", "td"],
      [!g.allowed ? "—" : g.on_reserved ? "能" : "不能", "td"],
    ];
    cells.forEach(([text, tag], index) => {
      const cell = document.createElement(tag);
      cell.textContent = text;
      if (index === 5 && g.owner === "other" && g.on_reserved && g.cores >= 1) cell.className = "warn";
      if (index === 1 && g.owner === "ours") cell.className = "ours";
      tr.append(cell);
    });
    return tr;
  });
  $("server-groups").replaceChildren(head, ...rows);
}

function renderServer(data) {
  const badge = $("server-badge");
  if (!data.running) {
    badge.textContent = "未运行";
    badge.className = "badge down";
    $("server-now").textContent = data.error || "";
    $("server-verdict").textContent = "";
    monitorDotState.server = "down";
    renderMonitorDots();
    return;
  }
  const [label, cls] = SERVER_STATE[data.state] || ["未知", "unknown"];
  monitorDotState.server = cls;
  renderMonitorDots();
  badge.textContent = label;
  badge.className = `badge ${cls}`;
  const c = data.cpu || {}, m = data.mem || {}, g = data.gpu || {}, layout = data.layout || {};
  const gpuText = g.available ?
    `GPU ${serverPct(g.util)} · 显存 ${(g.mem_used_mb / 1024).toFixed(1)} / ${(g.mem_total_mb / 1024).toFixed(1)} GB · ${Math.round(g.temp_c)}°C` :
    `GPU 未读取（${g.reason || "原因未知"}）`;
  $("server-now").textContent = `${layout.cores} 核 ${layout.threads} 线程 · CPU 忙 ${serverPct(c.total)}（预留线程 ${serverPct(c.reserved)}，` +
    `其余快线程 ${serverPct(c.fast_other)}，慢线程 ${serverPct(c.slow)}）· 负载 ${c.load?.[0]?.toFixed(1) ?? "—"} · ` +
    `内存 ${m.used_gb ?? "—"} / ${m.total_gb ?? "—"} GB · ${gpuText}`;
  $("server-path").textContent = `日志 ${data.log_dir}/`;
  const others = data.others_on_reserved || [];
  const vla = (data.groups || []).filter((row) => row.owner === "ours" && row.label.startsWith("VLA 模型"));
  const vlaText = vla.length ? `VLA 模型进程可以使用的线程：${vla.map((row) => row.allowed || "未知").join(" / ")}。` : "VLA 模型进程未运行。";
  const verdict = $("server-verdict");
  verdict.className = `link-line server-verdict ${others.length ? "warn" : ""}`;
  verdict.textContent = (others.length ?
    `别人的任务可以使用预留线程 ${layout.reserved}：${others.map((o) => `${o.label} ${o.cores.toFixed(1)} 核`).join("、")}。` :
    `预留线程 ${layout.reserved} 上没有别人的重任务（1 核以上）。`) + vlaText;
  renderServerCharts(data);
  renderServerGroups(data.groups || []);
  const events = (data.events || []).slice().reverse().slice(0, 8);
  $("server-events").replaceChildren(...events.map(([t, text]) => {
    const div = document.createElement("div");
    div.textContent = `${new Date(t * 1000).toLocaleTimeString("zh-CN", {hour12: false})} ${text}`;
    return div;
  }));
}

async function refreshServer() {
  if (serverInFlight) return;
  serverInFlight = true;
  try {
    const response = await fetch("/api/server", {signal: AbortSignal.timeout(3000)});
    renderServer(await response.json());
  } catch (error) {
    renderServer({running: false, error: "服务器资源状态读取失败"});
  } finally {
    serverInFlight = false;
  }
}

// Server-to-robot link strip (ops.link_monitor). Display only; it gates nothing.
let linkInFlight = false;
const LINK_STATE = {ok: ["正常", "up"], spiky: ["有抖动", "partial"], bad: ["有断续", "down"],
  down: ["不通", "down"], starting: ["启动中", "busy"]};
const SVG_NS = "http://www.w3.org/2000/svg";
const monitorDotState = {server: "unknown", link: "unknown", robot: "unknown"};

function renderMonitorDots() {
  const host = $("monitor-dots");
  if (!host) return;
  host.replaceChildren(...[["server", "大脑服务器资源"], ["link", "服务器到真机链路"], ["robot", "真机负载与 SONIC"]].map(([key, name]) => {
    const dot = document.createElement("span");
    dot.className = `dot ${monitorDotState[key]}`;
    dot.title = name;
    return dot;
  }));
}

function linkMs(value) {
  return value === null || value === undefined ? "—" : `${value}`;
}

function linkY(ms) {
  return 100 - 100 * Math.sqrt(Math.min(ms, 1000) / 1000);
}

function svgEl(name, attrs) {
  const el = document.createElementNS(SVG_NS, name);
  for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
  return el;
}

function renderLinkChart(series, spike, cutoff) {
  const parts = [];
  for (const ms of [spike, cutoff]) {
    parts.push(svgEl("line", {x1: 0, x2: 600, y1: linkY(ms), y2: linkY(ms),
      class: ms >= cutoff ? "ref cutoff" : "ref spike"}));
  }
  let path = "";
  let pen = false;
  for (const [t, ms] of series || []) {
    const x = (600 + (t / 300) * 600).toFixed(1);
    if (ms === null) {
      parts.push(svgEl("line", {x1: x, x2: x, y1: 0, y2: 10, class: "lost"}));
      pen = false;
      continue;
    }
    path += `${pen ? "L" : "M"}${x} ${linkY(ms).toFixed(1)}`;
    pen = true;
  }
  if (path) parts.push(svgEl("path", {d: path, class: "rtt"}));
  $("link-chart").replaceChildren(...parts);
}

function renderLinkStats(robot, router, spike, cutoff) {
  const table = $("link-stats");
  const head = document.createElement("tr");
  for (const text of ["", "平均", "P95", "最大", "丢包", ">200ms", ">500ms"]) {
    const th = document.createElement("th");
    th.textContent = text;
    head.append(th);
  }
  const rows = [head];
  const lines = [["10 秒", robot.windows?.["10s"]], ["1 分钟", robot.windows?.["60s"]],
    ["10 分钟", robot.windows?.["600s"]], ["路由器 1 分钟", router?.windows?.["60s"]]];
  for (const [label, w] of lines) {
    const tr = document.createElement("tr");
    const cells = [label, linkMs(w?.avg), linkMs(w?.p95), linkMs(w?.max),
      w?.sent ? `${w.lost}/${w.sent}` : "—", linkMs(w?.over_200), linkMs(w?.over_500)];
    cells.forEach((text, index) => {
      const td = document.createElement(index ? "td" : "th");
      td.textContent = text;
      if (index === 3 && w?.max >= cutoff || index === 4 && w?.lost || index === 6 && w?.over_500) td.className = "bad";
      else if (index === 3 && w?.max >= spike || index === 5 && w?.over_200) td.className = "warn";
      tr.append(td);
    });
    rows.push(tr);
  }
  table.replaceChildren(...rows);
}

function renderLink(data) {
  const badge = $("link-badge");
  if (!data.running) {
    badge.textContent = "未运行";
    badge.className = "badge down";
    $("link-now").textContent = data.error || "";
    monitorDotState.link = "down";
    renderMonitorDots();
    return;
  }
  const robot = data.robot || {};
  const [label, cls] = LINK_STATE[robot.state] || ["未知", "unknown"];
  monitorDotState.link = cls;
  renderMonitorDots();
  badge.textContent = label;
  badge.className = `badge ${cls}`;
  $("link-now").textContent = `${robot.host} 当前 ${linkMs(robot.last_rtt_ms)} ms · 每 ${robot.interval_s} 秒一次`;
  $("link-path").textContent = `日志 ${data.log_dir}/`;
  renderLinkChart(robot.series, data.spike_ms, data.cutoff_ms);
  renderLinkStats(robot, data.router, data.spike_ms, data.cutoff_ms);
  const wifi = data.wifi || {};
  if (wifi.available) {
    const age = Math.max(0, Math.round(Date.now() / 1000 - wifi.read_at));
    $("link-wifi").textContent = `机器人 Wi‑Fi：${wifi.ssid || "?"} · 信号 ${wifi.signal_dbm} dBm · AP ${wifi.bssid} · ` +
      `${wifi.freq_mhz} MHz · 发 ${wifi.tx_mbps} / 收 ${wifi.rx_mbps} Mbit/s · NX 负载 ${(wifi.load || [])[0] ?? "—"} · ${age} 秒前`;
  } else {
    $("link-wifi").textContent = `机器人 Wi‑Fi：未读取（${wifi.reason || "未知"}）`;
  }
  const events = (data.events || []).slice().reverse().slice(0, 6);
  $("link-events").replaceChildren(...events.map(([t, text]) => {
    const div = document.createElement("div");
    div.textContent = `${new Date(t * 1000).toLocaleTimeString("zh-CN", {hour12: false})} ${text}`;
    return div;
  }));
}

async function refreshLink() {
  if (linkInFlight) return;
  linkInFlight = true;
  try {
    const response = await fetch("/api/link", {signal: AbortSignal.timeout(3000)});
    renderLink(await response.json());
  } catch (error) {
    renderLink({running: false, error: "链路状态读取失败"});
  } finally {
    linkInFlight = false;
  }
}

// Robot (NX) load and SONIC health strip (ops.robot_monitor). Display only; it gates nothing.
let robotInFlight = false;
const ROBOT_STATE = {ok: ["正常", "up"], freezing: ["有冻结", "partial"], bad: ["延迟大", "down"],
  damping: ["锁阻尼", "down"], latched: ["保护锁定", "down"], sonic_down: ["SONIC 未运行", "unknown"], disconnected: ["未连接", "down"]};

function robotStateY(ms) {
  return 100 - 100 * Math.sqrt(Math.min(ms, 1000) / 1000);
}

function renderRobotCharts(data) {
  const x = (t) => (600 + (t / 600) * 600).toFixed(1);
  const series = data.load_series || [];
  const peak = Math.max(16, ...series.map(([, v]) => v));
  const y = (v) => (100 - 100 * Math.min(v, peak) / peak).toFixed(1);
  const loadParts = [svgEl("line", {x1: 0, x2: 600, y1: y(8), y2: y(8), class: "ref spike"})];
  let path = "";
  series.forEach(([t, v], i) => { path += `${i ? "L" : "M"}${x(t)} ${y(v)}`; });
  if (path) loadParts.push(svgEl("path", {d: path, class: "rtt"}));
  $("robot-load-chart").replaceChildren(...loadParts);
  const ty = (c) => (100 - 100 * (Math.min(Math.max(c, 30), 100) - 30) / 70).toFixed(1);
  const limits = data.session?.thermal_limits;
  const motorParts = [];
  if (limits) {
    motorParts.push(svgEl("line", {x1: 0, x2: 600, y1: ty(limits.casing), y2: ty(limits.casing), class: "ref spike"}));
    motorParts.push(svgEl("line", {x1: 0, x2: 600, y1: ty(limits.winding), y2: ty(limits.winding), class: "ref cutoff"}));
  }
  let mp = "";
  (data.motor_series || []).forEach(([t, c], i) => { mp += `${i ? "L" : "M"}${x(t)} ${ty(c)}`; });
  if (mp) motorParts.push(svgEl("path", {d: mp, class: "rtt"}));
  $("robot-motor-chart").replaceChildren(...motorParts);
  const freeze = data.freeze_ms || 50, big = data.big_ms || 500;
  const parts = [
    svgEl("line", {x1: 0, x2: 600, y1: robotStateY(freeze), y2: robotStateY(freeze), class: "ref spike"}),
    svgEl("line", {x1: 0, x2: 600, y1: robotStateY(big), y2: robotStateY(big), class: "ref cutoff"}),
  ];
  let low = "";
  (data.lowstate_series || []).forEach(([t, v], i) => { low += `${i ? "L" : "M"}${x(t)} ${robotStateY(v).toFixed(1)}`; });
  if (low) parts.push(svgEl("path", {d: low, class: "rtt"}));
  for (const [t, v] of data.stale_series || []) {
    parts.push(svgEl("line", {x1: x(t), x2: x(t), y1: 100, y2: robotStateY(v).toFixed(1), class: "lost"}));
  }
  $("robot-state-chart").replaceChildren(...parts);
  // Internal Ethernet: fewest packets in any 100 ms slot of each second. A dip means less data reached the NX.
  const net = data.net_series || [];
  const netParts = [];
  if (net.length) {
    const sorted = net.map(([, r]) => r).sort((a, b) => a - b);
    const usual = sorted[Math.floor(sorted.length / 2)] || 1;
    const ny = (v) => (100 - 100 * Math.min(v, usual * 1.25) / (usual * 1.25)).toFixed(1);
    netParts.push(svgEl("line", {x1: 0, x2: 600, y1: ny(usual / 2), y2: ny(usual / 2), class: "ref spike"}));
    let np = "";
    net.forEach(([t, r], i) => { np += `${i ? "L" : "M"}${x(t)} ${ny(r)}`; });
    netParts.push(svgEl("path", {d: np, class: "rtt"}));
    for (const [t, , , dropped] of net) {
      if (dropped) netParts.push(svgEl("line", {x1: x(t), x2: x(t), y1: 0, y2: 100, class: "lost"}));
    }
  }
  $("robot-net-chart").replaceChildren(...netParts);
}

// Robot Wi-Fi air interface and camera stream connection, once a second (ops.robot_monitor). Display only.
function renderAir(a, w, series) {
  const x = (t) => (600 + (t / 600) * 600).toFixed(1);
  const draw = (id, index, floor) => {
    const peak = Math.max(floor, ...series.map((row) => row[index] ?? 0));
    let path = "";
    let pen = false;
    for (const row of series) {
      const v = row[index];
      if (v === null || v === undefined) {
        pen = false;
        continue;
      }
      path += `${pen ? "L" : "M"}${x(row[0])} ${(100 - 100 * Math.min(v, peak) / peak).toFixed(1)}`;
      pen = true;
    }
    $(id).replaceChildren(...(path ? [svgEl("path", {d: path, class: "rtt"})] : []));
    return Math.round(peak);
  };
  $("air-up-legend").textContent = `真机无线上行流量，最近 10 分钟 · 图顶 = ${draw("air-up-chart", 1, 40)} Mbit/s`;
  $("air-backlog-legend").textContent = `相机连接里还没发出去的积压，最近 10 分钟 · 图顶 = ${draw("air-backlog-chart", 2, 512)} KB`;
  draw("air-busy-chart", 3, 100);
  if (!a || !w) {
    $("link-air").textContent = "无线空口与相机推流：等待真机监测数据";
    return;
  }
  const show = (v, digits = 0) => v === null || v === undefined ? "—" : Number(v).toFixed(digits);
  const seconds = (ms) => ms === null || ms === undefined ? null : ms / 1000;
  const age = Math.max(0, Math.round(Date.now() / 1000 - a.at));
  const camera = a.conns ?
    `相机 ${show(a.cam_mbps, 1)} Mbit/s，${a.conns} 路连接，积压 ${show(a.backlog_kb)} KB，TCP 往返 ${show(a.rtt_ms, 1)} ms` :
    "相机没有在推流";
  $("link-air").textContent = `无线空口：信道占用 ${show(a.clm)}% · 噪声 ${show(a.nhm)}% · 上行 ${show(a.up_mbps, 1)} Mbit/s（${camera}）· ` +
    `最近 10 分钟：信道占用平均 ${show(w.clm_avg)}% / 最高 ${show(w.clm_max)}%，上行平均 ${show(w.up_avg, 1)} Mbit/s，` +
    `积压平均 ${show(w.backlog_avg)} KB / 最大 ${show(w.backlog_max)} KB，重传 ${show(w.retrans_kb)} KB，` +
    `发送被服务器接收窗口限制共 ${show(seconds(w.rwnd_ms), 1)} 秒、被发送缓冲限制共 ${show(seconds(w.sndbuf_ms), 1)} 秒 · ` +
    `每秒一条，存 wifi.log · ${age} 秒前`;
}

function renderRobotNet(n, w) {
  if (!n || !w) {
    $("robot-net").textContent = "机身内部网：等待数据";
    return;
  }
  const sonic = n.pid ?
    `SONIC 线程等 CPU 最长 ${w.wait} ms/秒（${w.wait_thread}），收包线程单格最长 ${w.recv_wait} ms、连续整格 ${w.recv_run}` :
    "SONIC 未运行，暂无线程等待数据";
  $("robot-net").textContent = `机身内部网：每秒收 ${n.rx} 包（广播类 ${n.mc}）· 最近 10 分钟：每 0.1 秒最少 ${w.rmin} 包（广播类 ${w.mmin}），` +
    `缺口 ${w.dips} 次，NX 丢包 ${w.drops} · ${sonic} · 监测采样间隔最长 ${w.gap} ms`;
}

function renderRobotStats(windows) {
  const head = document.createElement("tr");
  for (const text of ["", "冻结次数", "最大冻结", "循环最大延迟", "锁阻尼", "左踝卡住", "左踝补偿介入"]) {
    const th = document.createElement("th");
    th.textContent = text;
    head.append(th);
  }
  const rows = [head];
  for (const [label, key] of [["1 分钟", "60s"], ["10 分钟", "600s"], ["本次 SONIC", "session"]]) {
    const w = windows?.[key] || {};
    const tr = document.createElement("tr");
    const cells = [label, w.stale ?? "—", w.stale_max ? `${w.stale_max} ms` : "—",
      w.lowstate_max ? `${w.lowstate_max} ms` : "—", w.damping ?? "—", w.ankle_lines ?? "—", w.ate_applied ?? "—"];
    cells.forEach((text, index) => {
      const td = document.createElement(index ? "td" : "th");
      td.textContent = text;
      if (index === 2 && w.stale_max >= 200 || index === 3 && w.lowstate_max >= 200 ||
          index === 4 && w.damping || index === 5 && w.ankle_lines) td.className = "bad";
      else if (index === 1 && w.stale || index === 2 && w.stale_max >= 50 || index === 6 && w.ate_applied) td.className = "warn";
      tr.append(td);
    });
    rows.push(tr);
  }
  $("robot-stats").replaceChildren(...rows);
}

function renderRobot(data) {
  const badge = $("robot-badge");
  if (!data.running) {
    badge.textContent = "未运行";
    badge.className = "badge down";
    $("robot-now").textContent = data.error || "";
    monitorDotState.robot = "down";
    renderAir(null, null, []);
    renderMonitorDots();
    return;
  }
  const [label, cls] = ROBOT_STATE[data.state] || ["未知", "unknown"];
  monitorDotState.robot = cls;
  renderMonitorDots();
  badge.textContent = label;
  badge.className = `badge ${cls}`;
  const load = data.load;
  const m = data.motor;
  const field = m?.field === "winding" ? "线圈" : m?.field === "casing" ? "外壳" : (m?.field || "");
  const motorText = m ? ` · 电机最高 ${m.motor_max}（${m.motor} ${field}，${Math.max(0, Math.round(Date.now() / 1000 - m.at))} 秒前）· 电量 ${m.soc}` :
    " · 电机温度：读取中";
  $("robot-now").textContent = load ?
    `NX 负载 ${load.l1.toFixed(1)}（8 核）· CPU 忙 ${load.busy}% · 可用内存 ${(load.avail_mb / 1024).toFixed(1)} GB · NX 芯片温度 ${load.tmax_c}°C${motorText}` :
    (data.error || "等待数据");
  $("robot-path").textContent = `日志 ${data.log_dir}/`;
  const s = data.session;
  if (s) {
    const running = load?.sonic_running;
    const mins = s.started ? Math.max(0, Math.round((Date.now() / 1000 - s.started) / 60)) : null;
    const age = running ? (mins !== null ? `（已运行 ${mins} 分钟）` : "") : "（已结束）";
    const a = s.last_ankle;
    const when = a?.at ? `${Math.max(0, Math.round(Date.now() / 1000 - a.at))} 秒前` : "接入监测前，时间未知";
    const ankle = a ? ` · 左踝最近（${when}）：${a.state}，目标 ${a.target_q.toFixed(2)} 实测 ${a.measured_q.toFixed(2)}` +
      `（差 ${a.error.toFixed(2)} rad）${a.winding ? `，俯仰/踝对温度 ${a.winding}°C` : ""}` : "";
    $("robot-session").textContent = `SONIC 会话 ${s.id}${age} · 版本 ${s.release} · ` +
      `左踝补偿 ${s.ate_mode ?? "?"} / ${s.ate_profile ?? "?"} / 站立修正 ${s.standing_adjustment ?? "?"} · ` +
      `热保护 ${s.thermal ?? "未见启用"} · 卡死保护自动解锁 ${s.stall_auto_recovery ?? "未启用"} · 规划器 ${s.planner_backend ?? "?"} · 指令线程 ${s.writer ?? "?"}${ankle}`;
  } else {
    $("robot-session").textContent = data.error ? `未连接：${data.error}` : "尚未发现 SONIC 会话";
  }
  renderRobotCharts(data);
  renderRobotNet(data.net, data.net_window);
  renderAir(data.air, data.air_window, data.air_series || []);
  renderRobotStats(data.windows);
  renderRobotCheck(data.checklist || []);
  renderRobotSessions(data.sessions || []);
  renderRobotIncidents(data.incidents || []);
  const top = (data.top || []).slice(0, 8).map(([pcpu, name]) => `${name} ${Math.round(pcpu)}%`).join(" · ");
  $("robot-top").textContent = top ? `最耗 CPU：${top}` : "";
  const events = (data.events || []).slice().reverse().slice(0, 8);
  $("robot-events").replaceChildren(...events.map(([t, text]) => {
    const div = document.createElement("div");
    div.textContent = `${new Date(t * 1000).toLocaleTimeString("zh-CN", {hour12: false})} ${text}`;
    return div;
  }));
}

function renderRobotCheck(items) {
  const host = $("robot-check");
  const mark = {ok: "✓", warn: "!", bad: "✗", info: "·"};
  const label = document.createElement("span");
  label.className = "robot-check-label";
  label.textContent = "站立前检查（仅提示）";
  host.replaceChildren(label, ...items.map(([level, name, text]) => {
    const chip = document.createElement("span");
    chip.className = `chk chk-${level}`;
    chip.textContent = `${mark[level] || "·"} ${name}：${text}`;
    return chip;
  }));
}

function renderRobotSessions(rows) {
  const table = $("robot-sessions");
  const head = document.createElement("tr");
  for (const text of ["会话", "版本", "时长", "冻结（次 / 最大）", "循环最大延迟", "锁阻尼", "左踝卡住", "补偿介入", "电机最高", "NX 负载最高", "结束"]) {
    const th = document.createElement("th");
    th.textContent = text;
    head.append(th);
  }
  const out = [head];
  for (const r of rows) {
    const tr = document.createElement("tr");
    const cells = [
      `${r.id}${r.source === "backfill" ? "（回溯）" : r.partial ? "（中途接入）" : ""}`,
      (r.release || "").replace(/^g1_2-/, ""),
      r.duration_min != null ? `${r.duration_min} 分` : "—",
      `${r.stale ?? 0} / ${r.stale_max ? r.stale_max + " ms" : "—"}`,
      r.lowstate_max ? `${r.lowstate_max} ms` : "—",
      r.damping ? `${r.damping}（${(r.damping_reasons || []).join(",")}）` : "0",
      r.ankle_lines ?? 0,
      r.ate_applied ?? 0,
      r.motor_max != null ? `${r.motor_max}°C ${r.motor_max_name || ""}` : "—",
      r.load_max != null ? r.load_max : "—",
      r.end_reason || "",
    ];
    cells.forEach((text, index) => {
      const td = document.createElement(index ? "td" : "th");
      td.textContent = text;
      if (index === 5 && r.damping || index === 4 && r.lowstate_max >= 200) td.className = "bad";
      else if (index === 6 && r.ankle_lines || index === 3 && r.stale) td.className = "warn";
      tr.append(td);
    });
    out.push(tr);
  }
  table.replaceChildren(...out);
}

function renderRobotIncidents(list) {
  $("robot-incidents").textContent = list.length ?
    "事故现场（锁阻尼时自动保存）：" + list.map((i) =>
      `${new Date(i.at * 1000).toLocaleTimeString("zh-CN", {hour12: false})} ${i.desc} → ${i.dir}`).join("；") : "";
}

async function refreshRobot() {
  if (robotInFlight) return;
  robotInFlight = true;
  try {
    const response = await fetch("/api/robot", {signal: AbortSignal.timeout(3000)});
    renderRobot(await response.json());
  } catch (error) {
    renderRobot({running: false, error: "真机状态读取失败"});
  } finally {
    robotInFlight = false;
  }
}

$("server-address").textContent = window.location.host;
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) { refresh(); loadLogs(false); }
});

render(true);
showLogPlaceholder();
loadLogs(true);
refresh();
refreshLink();
refreshRobot();
refreshServer();
setInterval(() => {
  if (!document.hidden) refreshServer();
}, 2000);
setInterval(() => {
  if (!document.hidden) refresh();
}, 3000);
setInterval(() => {
  if (!document.hidden) refreshLink();
}, 2000);
setInterval(() => {
  if (!document.hidden) refreshRobot();
}, 2000);
// Follow process output independently of slow health checks and service actions.
// loadLogs keeps one request in flight and discards replies for old selections.
setInterval(() => {
  if (!document.hidden) loadLogs(false);
}, 500);
