/* my-agent-platform console */

const state = {
  agents: [],
  models: [],
  mcp: [],
  liveMcp: [],
  skills: [],
  knowledge: [],
  channels: [],
  logs: [],
  channelBindings: [],
  channelChats: [],
  traces: [],
  traceOverview: null,
  identity: null,
  traceFilter: { kind: "", status: "", window: "" },
  toolGroups: [],
  current: null,
  view: "agents",
  threadId: null,
  filter: "",
  status: "all",
  wizard: { step: 0, model: null, name: "", desc: "", prompt: "", mcp: new Set(), skills: new Set(), knowledge: new Set() },
};

const $ = (id) => document.getElementById(id);

function canWriteCatalog() {
  // The role comes from the identity provider. A member may use the agents
  // of their tenant but does not change what the deployment offers.
  const role = (state.identity && state.identity.role) || "owner";
  return role === "owner" || role === "admin";
}

function canReviewSkills() {
  // Approving, rejecting and rolling out a skill is owner only (catalog:review).
  const role = (state.identity && state.identity.role) || "owner";
  return role === "owner";
}

const SKILL_STATE_LABEL = { draft: "草稿", pending: "待审", approved: "已批准", rejected: "已拒绝" };
const SKILL_STATE_BADGE = { draft: "draft", pending: "draft", approved: "published", rejected: "failed" };

function skillUsable(item) {
  return item.usable !== undefined ? item.usable : item.enabled !== false;
}

function rolloutText(rollout) {
  if (!rollout) return "";
  if (rollout.mode === "all") return "全部租户";
  return rollout.tenants && rollout.tenants.length ? "本租户 + " + rollout.tenants.join(", ") : "仅本租户";
}

function headers(extra) {
  // The placeholder headers are only meaningful in the development mode.
  // With a real identity provider the session cookie decides who the caller
  // is, and sending a self declared identity would only be misleading.
  const h = {};
  if (!state.identity || state.identity.provider === "dev") {
    h["X-Platform-Tenant"] = "acme";
    h["X-Platform-User"] = "alice";
  }
  return Object.assign(h, extra || {});
}

async function loadIdentity() {
  try {
    state.identity = await api("GET", "/platform/v1/auth/me");
  } catch (e) {
    state.identity = { authenticated: false, provider: "dev" };
  }
  renderIdentity();
  return state.identity;
}

function renderIdentity() {
  const identity = state.identity || {};
  const screen = $("login-screen");
  if (screen) {
    const needsLogin = identity.provider !== "dev" && !identity.authenticated;
    screen.classList.toggle("hidden", !needsLogin);
    if (needsLogin) {
      $("login-hint").textContent =
        "身份提供方：" + identity.provider + "。点击登录后会被带到它的登录页。";
    }
  }
  const logout = $("logout-link");
  if (logout) logout.hidden = identity.provider === "dev" || !identity.authenticated;
  // The markup ships a placeholder name; showing it before this call would
  // invent an identity the browser has not proven yet. Dev mode is the one
  // case where the placeholder is the real caller.
  const block = $("user-block");
  if (block) block.hidden = !(identity.authenticated || identity.provider === "dev");
  if (identity.authenticated) {
    $("user-name").textContent = identity.display_name || identity.user || "-";
    $("ws-name").textContent = $("user-tenant").textContent = identity.tenant || "-";
    $("user-avatar").textContent = $("user-name").textContent.slice(0,1).toUpperCase();
  }
}

function describeApiError(detail) {
  if (typeof detail === "string") return detail;
  // FastAPI validation errors are a list of {loc, msg}; show them as sentences.
  if (Array.isArray(detail)) {
    return detail.map((item) => {
      if (!item || typeof item !== "object") return String(item);
      const where = Array.isArray(item.loc) ? item.loc.filter((p) => p !== "body").join(".") : "";
      return (where ? where + ": " : "") + (item.msg || JSON.stringify(item));
    }).join("；");
  }
  return JSON.stringify(detail);
}

async function api(method, path, body) {
  const opts = { method: method, headers: headers({ "Content-Type": "application/json" }) };
  if (body !== undefined) opts.body = JSON.stringify(body);
  const res = await fetch(path, opts);
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch (e) { data = text; }
  if (!res.ok) {
    const detail = data && data.detail ? data.detail : text;
    throw new Error(describeApiError(detail));
  }
  return data;
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

function initials(name) {
  const parts = String(name || "?").split(/[-_\s]+/).filter(Boolean);
  if (!parts.length) return "?";
  return parts.slice(0, 2).map((p) => p[0]).join("");
}

function formatTokens(n) {
  if (n === null || n === undefined) return "-";
  if (n >= 1000000) return (n / 1000000).toFixed(1) + "M";
  if (n >= 1000) return (n / 1000).toFixed(1) + "k";
  return String(n);
}

let toastTimer = null;
function toast(message, isError) {
  const node = $("toast");
  node.textContent = message;
  node.className = "toast show" + (isError ? " err" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.className = "toast"; }, 4000);
}

/* ------------------------------ views ------------------------------ */

const VIEW_META = {
  agents: ["Agent 工作室", "创建、配置和管理工作区中的智能体"],
  lab: ["评测中心", "在相同任务下对比执行框架与沙箱的表现"],
  models: ["模型", "平台的模型目录，下发后立即在 DeerFlow 生效"],
  mcp: ["MCP 中心", "工具来源的注册与下发"],
  skills: ["Skill 中心", "部署内技能的审核、灰度与启用状态"],
  knowledge: ["知识库", "租户可绑定的知识库；检索由 DeerFlow 侧的 provider 完成"],
  channels: ["渠道", "把外部 IM 的会话绑定到租户的 Agent"],
  alerts: ["告警看板", "预算、run 失败、飞书确认与租约过期的告警规则和看板"],
  traces: ["可观测性", "控制面与 DeerFlow 运行时的调用链"],
  logs: ["日志", "独立于调用链的日志通道"],
};

function switchView(view) {
  state.view = view;
  $("new-agent").hidden = view !== "agents";
  $("crumb-title").textContent = view === "agents" ? "工作室" : VIEW_META[view][0];
  if (location.hash !== "#"+view) history.replaceState(null,"","#"+view);
  showNav(false);
  if (view === "lab") loadLab();
  document.querySelectorAll(".rail-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === view);
  });
  document.querySelectorAll(".view").forEach((v) => {
    v.classList.toggle("hidden", v.id !== "view-" + view);
  });
  const meta = VIEW_META[view] || VIEW_META.agents;
  $("page-title").textContent = meta[0];
  $("page-sub").textContent = meta[1];
  if (view === "agents") { renderAgents(); renderStats(); }
  if (view === "models") renderModels();
  if (view === "mcp") renderMcp();
  if (view === "skills") renderSkills();
  if (view === "knowledge") renderKnowledge();
  if (view === "channels") loadChannels();
  if (view === "alerts") loadAlerts();
  if (view === "traces") showObservations(!$("lf-view").hidden);
  if (view === "logs") loadLogs();
}

/* ------------------------------ agents ------------------------------ */

async function loadAgents() {
  try {
    state.agents = await api("GET", "/platform/v1/agents");
    renderAgents();
  } catch (e) {
    toast("加载 Agent 列表失败: " + e.message, true);
  }
}

/* ------------------------------ wizard ------------------------------ */

const runtimeSandboxes = {disabled:"关闭工具", seatbelt:"macOS Seatbelt", docker:"Docker · runc"};
const WIZARD_STEPS = ["框架与模型", "提示词", "能力", "确认"];

function openWizard() {
  state.wizard = {
    step: 0,
    harness: "deerflow",
    sandbox: "gateway",
    model: state.models.length ? state.models[0].name : null,
    name: "",
    desc: "",
    prompt: "",
    mcp: new Set(),
    skills: new Set(),
    knowledge: new Set(),
  };
  const overlay = $("wizard");
  overlay.innerHTML = "";
  overlay.appendChild(buildWizardShell());
  overlay.classList.remove("hidden");
  renderWizard();
  const wiz = state.wizard;
  api("GET", "/platform/v1/runtime/targets").then(targets => {
    wiz.targets = targets;
  }).catch(error => {
    wiz.loadError = error.message;
  }).finally(() => {
    if (wiz === state.wizard && wiz.step === 0 && $("wizard-body")) renderWizard();
  });
}

function closeWizard() {
  $("wizard").classList.add("hidden");
  $("wizard").innerHTML = "";
}

function buildWizardShell() {
  const box = el("div", "wizard");

  const head = el("div", "wizard-head");
  head.appendChild(el("h2", "wizard-title", "创建 Agent"));
  head.appendChild(el("p", "wizard-sub", "先选择执行框架，再配置模型、提示词和可用工具。"));
  box.appendChild(head);

  const steps = el("div", "steps");
  steps.id = "wizard-steps";
  box.appendChild(steps);

  const body = el("div", "wizard-body");
  body.id = "wizard-body";
  box.appendChild(body);

  const foot = el("div", "wizard-foot");
  foot.id = "wizard-foot";
  box.appendChild(foot);

  return box;
}

function renderWizard() {
  const wiz = state.wizard;

  const steps = $("wizard-steps");
  steps.innerHTML = "";
  WIZARD_STEPS.forEach((label, index) => {
    const step = el("div", "step" + (index === wiz.step ? " active" : "") + (index < wiz.step ? " done" : ""));
    step.appendChild(el("span", "step-num", index < wiz.step ? "✓" : String(index + 1)));
    step.appendChild(el("span", null, label));
    steps.appendChild(step);
    if (index < WIZARD_STEPS.length - 1) steps.appendChild(el("span", "step-line"));
  });

  const body = $("wizard-body");
  body.innerHTML = "";
  if (wiz.step === 0) buildStepModel(body);
  if (wiz.step === 1) buildStepPrompt(body);
  if (wiz.step === 2) buildStepCapabilities(body);
  if (wiz.step === 3) buildStepConfirm(body);

  const foot = $("wizard-foot");
  foot.innerHTML = "";
  const cancel = el("button", "btn ghost", "取消");
  cancel.onclick = closeWizard;
  foot.appendChild(cancel);
  foot.appendChild(el("span", "spacer"));
  const back = el("button", "btn", "上一步");
  back.disabled = wiz.step === 0;
  back.onclick = () => { wiz.step -= 1; renderWizard(); };
  foot.appendChild(back);
  const next = el("button", "btn primary", wiz.step === WIZARD_STEPS.length - 1 ? "创建并发布" : "下一步");
  next.onclick = () => wizardNext();
  foot.appendChild(next);
}

function buildStepModel(body) {
  const wiz = state.wizard;
  const native = wiz.targets?.can_write && wiz.targets.native;
  const choices = el("div", "tabs");
  for (const [id, title] of Object.entries(harnessNames)) {
    const option = el("button", "", title);
    option.setAttribute("aria-pressed", id === wiz.harness);
    option.disabled = id !== "deerflow" && !native?.harnesses?.[id];
    option.onclick = () => {
      if (id === wiz.harness) return;
      wiz.harness = id;
      wiz.sandbox = id === "deerflow" ? "gateway" : "disabled";
      wiz.model = id === "deerflow" ? state.models[0]?.name : native.model;
      wiz.mcp.clear();
      wiz.skills.clear();
      wiz.knowledge.clear();
      renderWizard();
    };
    choices.append(option);
  }
  body.append(choices);
  if (wiz.harness !== "deerflow") {
    body.append(el("div", "hint", "仅创建者可见。使用该租户执行机提供的模型，支持多轮文本对话。"),
      el("strong", "", wiz.model));
    return;
  }
  if (!native) body.append(el("div","hint", wiz.loadError || (!wiz.targets ? "正在检查独立执行框架…" :
    wiz.targets.can_write ? "DSH 和 Pi 需要本租户的执行机上线。" : "DSH 和 Pi 仅向租户管理员开放。")));
  body.appendChild(el("div", "hint", "选择 Agent 运行时使用的模型 profile。"));
  const grid = el("div", "choice-grid");
  if (!state.models.length) {
    body.appendChild(el("div", "hint", "部署里还没有模型，请先在「模型」页加入。"));
    return;
  }
  state.models.forEach((model) => {
    const btn = el("button", "choice" + (state.wizard.model === model.name ? " selected" : ""));
    btn.type = "button";
    const title = el("div", "choice-title", model.display_name || model.name);
    const sub = el("div", "choice-sub", model.model || model.name);
    btn.appendChild(title);
    btn.appendChild(sub);
    if (state.wizard.model === model.name) btn.appendChild(el("span", "choice-check", "✓"));
    btn.onclick = () => { state.wizard.model = model.name; renderWizard(); };
    grid.appendChild(btn);
  });
  body.appendChild(grid);
}

function buildStepPrompt(body) {
  const name = el("input");
  name.id = "w-name";
  name.placeholder = "research-bot";
  name.value = state.wizard.name || "";
  const nameField = el("label", "field");
  nameField.appendChild(el("span", null, "名称"));
  nameField.appendChild(name);
  body.appendChild(nameField);

  const desc = el("input");
  desc.id = "w-desc";
  desc.placeholder = "这个 Agent 做什么";
  desc.value = state.wizard.desc || "";
  const descField = el("label", "field");
  descField.appendChild(el("span", null, "描述"));
  descField.appendChild(desc);
  body.appendChild(descField);

  const prompt = el("textarea");
  prompt.id = "w-prompt";
  prompt.rows = 8;
  prompt.placeholder = "你是一个…";
  prompt.value = state.wizard.prompt || "";
  const promptField = el("label", "field");
  promptField.appendChild(el("span", null, "系统提示词"));
  promptField.appendChild(el("span", null, ""));
  promptField.appendChild(prompt);
  body.appendChild(promptField);
  body.appendChild(el("div", "hint", state.wizard.harness === "deerflow" ? "系统提示词会写成 DeerFlow 的 SOUL.md。" : "系统提示词最多 16000 字，每轮携带最近 8 轮成功对话。"));
}

function buildStepCapabilities(body) {
  const wiz = state.wizard;
  if (wiz.harness !== "deerflow") {
    body.append(el("strong", "", "工具执行环境"),
      el("div", "hint", "沙箱只运行只读的 text_stats 工具，统计本轮消息的字数、行数和字节数。框架和模型请求由执行机处理。"));
    const grid = el("div", "choice-grid");
    for (const id of wiz.targets.native.sandboxes) {
      const option = el("button", "choice" + (id === wiz.sandbox ? " selected" : ""), runtimeSandboxes[id]);
      option.setAttribute("aria-pressed", id === wiz.sandbox);
      option.onclick = () => { wiz.sandbox = id; renderWizard(); };
      grid.append(option);
    }
    body.append(grid, el("div", "hint", "MCP、Skill、知识库和审批仅在 DeerFlow 中可用。"));
    return;
  }
  body.appendChild(el("div", "hint", "勾选这个 Agent 可以使用的 MCP server 与 Skill。发布时写进 Agent 的白名单；不勾选则继承部署默认。已在中心停用的项不可选。"));

  body.appendChild(el("div", "field", "MCP server"));
  const mcpList = el("div", "pick-list");
  mcpList.id = "mcp-picks";
  if (!state.mcp.length) {
    mcpList.appendChild(el("div", "hint", "目录里还没有 MCP server。"));
  }
  state.mcp.forEach((item) => {
    const on = state.wizard.mcp.has(item.installation_id);
    const usable = item.enabled !== false;
    const pick = el("div", "pick" + (on ? " on" : "") + (usable ? "" : " off"));
    const box = el("span", "pick-box", on ? "✓" : "");
    const text = el("div", "pick-text");
    text.appendChild(el("div", "pick-name", item.installation_id));
    const detail = item.transport + " · " + (item.command || item.url || "");
    text.appendChild(el("div", "pick-desc", usable ? detail : detail + "（已在 MCP 中心停用）"));
    pick.appendChild(box);
    pick.appendChild(text);
    if (usable) {
      pick.onclick = () => {
        if (state.wizard.mcp.has(item.installation_id)) state.wizard.mcp.delete(item.installation_id);
        else state.wizard.mcp.add(item.installation_id);
        renderWizard();
      };
    }
    mcpList.appendChild(pick);
  });
  body.appendChild(mcpList);

  body.appendChild(el("div", "field", "Skill"));
  const skillList = el("div", "pick-list");
  skillList.id = "skill-picks";
  if (!state.skills.length) {
    skillList.appendChild(el("div", "hint", "部署里没有发现 skill。"));
  }
  state.skills.forEach((item) => {
    const on = state.wizard.skills.has(item.name);
    const usable = skillUsable(item);
    const pick = el("div", "pick" + (on ? " on" : "") + (usable ? "" : " off"));
    pick.appendChild(el("span", "pick-box", on ? "✓" : ""));
    const text = el("div", "pick-text");
    text.appendChild(el("div", "pick-name", item.name));
    text.appendChild(el("div", "pick-desc", usable ? (item.description || "") : (item.description || "") + "（" + (item.blocked_reason || "已在 Skill 中心停用") + "）"));
    pick.appendChild(text);
    if (usable) {
      pick.onclick = () => {
        if (state.wizard.skills.has(item.name)) state.wizard.skills.delete(item.name);
        else state.wizard.skills.add(item.name);
        renderWizard();
      };
    }
    skillList.appendChild(pick);
  });
  body.appendChild(skillList);

  body.appendChild(el("div", "field", "知识库"));
  const kbList = el("div", "pick-list");
  kbList.id = "knowledge-picks";
  if (!state.knowledge.length) {
    kbList.appendChild(el("div", "hint", "知识库中心里还没有知识库。"));
  }
  state.knowledge.forEach((item) => {
    const on = state.wizard.knowledge.has(item.name);
    const usable = item.enabled !== false;
    const pick = el("div", "pick" + (on ? " on" : "") + (usable ? "" : " off"));
    pick.appendChild(el("span", "pick-box", on ? "✓" : ""));
    const text = el("div", "pick-text");
    text.appendChild(el("div", "pick-name", item.display_name || item.name));
    text.appendChild(el("div", "pick-desc",
      usable ? (item.description || item.dataset_id) : (item.description || item.dataset_id) + "（已在知识库中心停用）"));
    pick.appendChild(text);
    if (usable) {
      pick.onclick = () => {
        if (state.wizard.knowledge.has(item.name)) state.wizard.knowledge.delete(item.name);
        else state.wizard.knowledge.add(item.name);
        renderWizard();
      };
    }
    kbList.appendChild(pick);
  });
  body.appendChild(kbList);
}

function buildStepConfirm(body) {
  const rows = [
    ["模型", state.wizard.model || "-"],
    ["名称", state.wizard.name || "-"],
    ["描述", state.wizard.desc || "-"],
    ["MCP", state.wizard.mcp.size ? Array.from(state.wizard.mcp).join(", ") : "继承部署默认"],
    ["Skill", state.wizard.skills.size ? Array.from(state.wizard.skills).join(", ") : "继承部署默认"],
    ["知识库", state.wizard.knowledge.size ? Array.from(state.wizard.knowledge).join(", ") : "不启用检索"],
  ];
  const wiz = state.wizard;
  if (wiz.harness !== "deerflow") rows.splice(3, 3, ["工具环境", runtimeSandboxes[wiz.sandbox]]);
  rows.unshift(["框架", harnessNames[wiz.harness]]);
  const summary = el("div", "summary");
  rows.forEach(([key, value]) => {
    const row = el("div", "summary-row");
    row.appendChild(el("div", "summary-key", key));
    row.appendChild(el("div", "summary-val", value));
    summary.appendChild(row);
  });
  body.appendChild(summary);
  body.appendChild(el("div", "hint", "创建后会写入平台目录，并发布到所选执行框架。"));
}

function wizardNext() {
  const wiz = state.wizard;
  if (wiz.step === 0) {
    if (!wiz.model) { toast("请先选择一个模型", true); return; }
    wiz.step = 1; renderWizard(); return;
  }
  if (wiz.step === 1) {
    // The body is rebuilt on every step change, so keep what was typed.
    wiz.name = (($("w-name") || {}).value || "").trim();
    wiz.desc = (($("w-desc") || {}).value || "").trim();
    wiz.prompt = (($("w-prompt") || {}).value || "").trim();
    if (!wiz.name) { toast("请填写 Agent 名称", true); return; }
    if (!wiz.prompt) { toast("请填写系统提示词", true); return; }
    wiz.step = 2; renderWizard(); return;
  }
  if (wiz.step === 2) { wiz.step = 3; renderWizard(); return; }
  createFromWizard();
}

async function createFromWizard() {
  const wiz = state.wizard;
  const definition = {
    schema_version: "1.0",
    name: wiz.name,
    display_name: wiz.name,
    description: wiz.desc,
    system_prompt: wiz.prompt,
    model: { ref: wiz.model, thinking_enabled: false },
    visibility: "private",
  };
  // Only send a whitelist when the user made one. An empty list means
  // "disable everything" to DeerFlow, while an absent field means
  // "inherit the deployment default".
  if (wiz.harness !== "deerflow") {
    definition.runtime = {harness: wiz.harness, sandbox: wiz.sandbox, memory_enabled: false};
  }
  if (wiz.mcp.size) definition.mcp = { installations: Array.from(wiz.mcp) };
  if (wiz.skills.size) definition.skills = { enabled: Array.from(wiz.skills) };
  if (wiz.knowledge.size) definition.knowledge = { bases: Array.from(wiz.knowledge) };
  try {
    const agent = await api("POST", "/platform/v1/agents", definition);
    await api("POST", "/platform/v1/agents/" + agent.name + "/publish");
    closeWizard();
    toast("已创建并发布: " + agent.name);
    await loadAgents();
    renderStats();
    openAgent(agent.name);
  } catch (e) {
    toast("创建失败: " + e.message, true);
  }
}
/* ------------------------------ drawer ------------------------------ */

function closeDrawer() {
  $("drawer-veil").hidden = true;
  $("drawer").classList.add("hidden");
  $("drawer").innerHTML = "";
  state.current = null;
  state.threadId = null;
}

async function openAgent(name) {
  let agent = null;
  try {
    agent = await api("GET", "/platform/v1/agents/" + name);
  } catch (e) {
    toast("打开 Agent 失败: " + e.message, true);
    return;
  }
  state.current = agent;
  state.threadId = null;

  const drawer = $("drawer");
  drawer.innerHTML = "";

  const head = el("div", "drawer-head");
  const title = el("div", "drawer-title", agent.definition?.display_name || agent.name);
  head.append(avatar(agent.name), title);
  const right = el("div", "panel-foot");
  right.appendChild(el("span", "badge " + agent.status, statuses[agent.status]));
  const close = el("button", "btn sm ghost", "关闭");
  close.onclick = closeDrawer;
  right.appendChild(close);
  head.appendChild(right);
  drawer.appendChild(head);

  const body = el("div", "drawer-body");

  const def = agent.definition || {};
  const runtime = def.runtime || {};
  const native = runtime.harness && runtime.harness !== "deerflow";
  const info = [
    ["模型", (def.model && def.model.ref) || "-"],
    ["描述", def.description || "-"],
    ["白名单 MCP", (def.mcp && def.mcp.installations || []).join(", ") || "继承全部"],
    ["白名单 Skill", (def.skills && def.skills.enabled || []).join(", ") || "继承全部"],
    ["二次确认", describeConfirmation(def.confirmation)],
    ["运行时鉴权", describeAuthz(def.authz)],
  ];
  if (native) info.splice(2, 4, ["工具环境", runtimeSandboxes[runtime.sandbox]]);
  info.unshift(["框架", harnessNames[runtime.harness || "deerflow"]]);
  info.forEach(([key, value]) => {
    const row = el("div", "summary-row");
    row.appendChild(el("div", "summary-key", key));
    row.appendChild(el("div", "summary-val", value));
    body.appendChild(row);
  });

  const promptBox = el("div", "field");
  promptBox.appendChild(el("span", null, "系统提示词"));
  const promptText = el("div", "panel-detail", def.system_prompt || "-");
  promptText.style.whiteSpace = "pre-wrap";
  promptBox.appendChild(promptText);
  body.appendChild(promptBox);

  const actions = el("div", "panel-foot");
  if (!native) {
    // The binding that actually takes effect is the whitelist intersected
    // with the deployment state, so show that rather than the raw definition.
    const effective = effectiveBinding(def);
    const bindBox = el("div", "field");
    bindBox.appendChild(el("span", null, "生效的绑定（白名单 ∩ 部署启用状态）"));
    const bindRows = el("div", "summary");
    [["MCP", effective.mcp.join(", ") || "无"], ["Skill", effective.skills.join(", ") || "无"]].forEach(([k, v]) => {
      const row = el("div", "summary-row");
      row.appendChild(el("div", "summary-key", k));
      row.appendChild(el("div", "summary-val", v));
      bindRows.appendChild(row);
    });
    bindBox.appendChild(bindRows);
    body.appendChild(bindBox);

    const editBind = el("button", "btn sm", "编辑绑定");
    editBind.onclick = () => openBindingEditor(agent);
    actions.appendChild(editBind);
    const editConfirm = el("button", "btn sm", "二次确认");
    editConfirm.id = "edit-confirmation";
    editConfirm.onclick = () => openConfirmationEditor(agent);
    actions.appendChild(editConfirm);
    const editAuthz = el("button", "btn sm", "鉴权");
    editAuthz.id = "edit-authz";
    editAuthz.onclick = () => openAuthzEditor(agent);
    actions.appendChild(editAuthz);
  }
  if (agent.status !== "published") {
    const pub = el("button", "btn primary sm", "发布到 " + harnessNames[runtime.harness || "deerflow"]);
    pub.onclick = async () => {
      try {
        await api("POST", "/platform/v1/agents/" + agent.name + "/publish");
        toast("已发布");
        await loadAgents();
        renderStats();
        openAgent(agent.name);
      } catch (e) { toast("发布失败: " + e.message, true); }
    };
    actions.appendChild(pub);
  }
  const arch = el("button", "btn sm danger", "归档");
  arch.onclick = async () => {
    if (!confirm("确定归档 " + agent.name + "？归档后将无法发起对话。")) return;
    try {
      await api("DELETE", "/platform/v1/agents/" + agent.name);
      toast("已归档");
      closeDrawer();
      await loadAgents();
      renderStats();
    } catch (e) { toast("归档失败: " + e.message, true); }
  };
  actions.appendChild(arch);
  body.appendChild(actions);

  const meta = el("details","drawer-details");
  meta.open = agent.status !== "published";
  const items = [...body.children];
  meta.append(el("summary", "", "配置与系统提示词"), ...items.slice(0,-1));
  body.prepend(meta);
  const messages = el("div", "messages");
  messages.append(el("div","chat-intro", agent.status === "published" ? "发送消息，开始测试对话" : "发布后可测试对话"));
  messages.id = "chat-messages";
  body.appendChild(messages);

  const composer = el("div", "composer");
  const input = el("textarea");
  input.id = "chat-input";
  input.rows = 2;
  input.placeholder = "说点什么…（Enter 发送）";
  input.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); sendChat(); }
  });
  const send = el("button", "btn primary", "发送");
  send.onclick = sendChat;
  send.disabled = input.disabled = agent.status !== "published";
  composer.appendChild(input);
  composer.appendChild(send);
  body.appendChild(composer);

  drawer.appendChild(body);
  $("drawer-veil").hidden = false;
  drawer.classList.remove("hidden");
}

function appendBubble(who, text, kind) {
  const box = $("chat-messages");
  if (!box) return;
  const bubble = el("div", "bubble " + (kind || "assistant"));
  if (who) bubble.appendChild(el("div", "who", who));
  bubble.appendChild(document.createTextNode(text));
  box.appendChild(bubble);
  box.scrollTop = box.scrollHeight;
  return bubble;
}

async function nativeChat(path, body, input) {
  const {run_id} = await api("POST", path + "/runs", body);
  for (let i = 0; i < 420 && input.isConnected; i++) {
    await new Promise(resolve => setTimeout(resolve, 500));
    const run = await api("GET", path + "/runs/" + run_id);
    if (run.status === "succeeded") return run;
    if (["failed", "interrupted"].includes(run.status)) throw new Error(run.error || "执行中断");
  }
  throw new Error("等待超时，请先查询任务 " + run_id + " 的状态。");
}

async function sendChat() {
  const input = $("chat-input");
  const text = input.value.trim();
  if (!text || !state.current || input.disabled) return;
  if (state.current.status !== "published") { toast("请先发布这个 Agent", true); return; }
  $("chat-messages").querySelector(".chat-intro")?.remove();
  input.disabled = true;
  input.nextElementSibling.disabled = true;
  input.value = "";
  appendBubble("你", text, "user");
  const pending = appendBubble("系统", "思考中…", "system");
  try {
    const body = { message: text };
    if (state.threadId) body.thread_id = state.threadId;
    const path = "/platform/v1/agents/" + state.current.name;
    const harness = state.current.definition.runtime?.harness;
    const out = harness && harness !== "deerflow" ? await nativeChat(path, body, input) : await api("POST", path + "/chat", body);
    if (!input.isConnected) return;
    state.threadId = out.thread_id;
    if (pending) pending.remove();
    appendBubble(state.current.definition.display_name || state.current.name, out.reply || "(空回复)", "assistant");
    const exec = out.execution;
    if (exec) appendBubble("", harnessNames[exec.harness] + " · " + runtimeSandboxes[exec.sandbox] +
      " · 模型 " + exec.model_calls + " 次 · 工具 " + exec.tool_calls + " 次", "system");
  } catch (e) {
    if (pending) pending.remove();
    if (input.isConnected) appendBubble("系统", "调用失败: " + e.message, "system");
  } finally {
    input.disabled = input.nextElementSibling.disabled = false;
    input.focus();
  }
}

/* ------------------------------ catalogs ------------------------------ */

async function loadCatalogs() {
  // Each catalog is loaded on its own: one endpoint hiccup must not blank
  // the other three.
  const [models, mcp, skills, knowledge] = await Promise.all([
    api("GET", "/platform/v1/runtime/models").catch(() => null),
    api("GET", "/platform/v1/catalog/mcp").catch(() => null),
    api("GET", "/platform/v1/catalog/skills").catch(() => null),
    api("GET", "/platform/v1/catalog/knowledge-bases").catch(() => null),
  ]);
  const failed = [models, mcp, skills, knowledge].filter((result) => result === null).length;
  if (models) state.models = models.models || models;
  if (mcp) {
    state.mcp = mcp.platform || [];
    state.liveMcp = mcp.deerflow || {};
  }
  if (skills) state.skills = skills.skills || [];
  if (knowledge) state.knowledge = knowledge.knowledge_bases || [];
  if (failed === 4) toast("加载目录失败", true);
  else if (failed) toast("部分目录加载失败", true);
}

function renderModels() {
  const grid = $("model-list");
  grid.innerHTML = "";
  const rows = state.models;
  if (!rows.length) {
    grid.appendChild(el("div", "hint", "部署里还没有模型。"));
    return;
  }
  rows.forEach((model) => {
    const panel = el("div", "panel");
    const top = el("div", "panel-top");
    top.appendChild(el("div", "panel-icon", initials(model.name)));
    const names = el("div");
    names.appendChild(el("div", "panel-name", model.display_name || model.name));
    names.appendChild(el("div", "panel-sub", model.model || model.name));
    top.appendChild(names);
    panel.appendChild(top);
    panel.appendChild(el("div", "panel-detail", "来源: " + (model.source || "config")));
    const foot = el("div", "panel-foot");
    foot.appendChild(el("span", "badge " + (model.source === "managed" ? "ok" : "draft"), model.source || "config"));
    panel.appendChild(foot);
    grid.appendChild(panel);
  });
}

function renderMcp() {
  const grid = $("mcp-list");
  grid.innerHTML = "";
  if (!state.mcp.length) {
    grid.appendChild(el("div", "hint", "还没有接入 MCP server。"));
  }
  state.mcp.forEach((item) => {
    const panel = el("div", "panel");
    const top = el("div", "panel-top");
    top.appendChild(el("div", "panel-icon", initials(item.installation_id)));
    const names = el("div");
    names.appendChild(el("div", "panel-name", item.installation_id));
    names.appendChild(el("div", "panel-sub", item.transport + " · " + (item.command || item.url || "")));
    top.appendChild(names);
    panel.appendChild(top);
    if (item.description) panel.appendChild(el("div", "panel-detail", item.description));
    const foot = el("div", "panel-foot");
    foot.appendChild(el("span", "badge " + (item.enabled ? "published" : "archived"), item.enabled ? "enabled" : "disabled"));
    const spacer = el("span");
    spacer.style.flex = "1";
    foot.appendChild(spacer);
    const del = el("button", "link-btn danger", "删除");
    del.onclick = async () => {
      try {
        await api("DELETE", "/platform/v1/catalog/mcp/" + encodeURIComponent(item.installation_id));
        toast("已删除");
        await loadCatalogs(); renderMcp();
      } catch (e) { toast("删除失败: " + e.message, true); }
    };
    foot.appendChild(del);
    panel.appendChild(foot);
    grid.appendChild(panel);
  });

  const live = $("mcp-live");
  live.innerHTML = "";
  const keys = Object.keys(state.liveMcp || {});
  $("mcp-live-count").textContent = keys.length + " 个";
  keys.forEach((key) => {
    const server = state.liveMcp[key] || {};
    const panel = el("div", "panel");
    const top = el("div", "panel-top");
    top.appendChild(el("div", "panel-icon", initials(key)));
    const names = el("div");
    names.appendChild(el("div", "panel-name", key));
    names.appendChild(el("div", "panel-sub", server.type || ""));
    top.appendChild(names);
    panel.appendChild(top);
    const foot = el("div", "panel-foot");
    foot.appendChild(el("span", "badge " + (server.enabled ? "published" : "archived"), server.enabled ? "enabled" : "disabled"));
    panel.appendChild(foot);
    live.appendChild(panel);
  });
}

async function skillAction(label, request) {
  try {
    await request();
    toast(label);
    await loadCatalogs(); renderSkills();
  } catch (e) { toast("操作被拒绝: " + e.message, true); }
}

function parseRollout(text) {
  const value = text.trim();
  if (value.toLowerCase() === "all") return { mode: "all", tenants: [] };
  return { mode: "tenants", tenants: value.split(/[,\s]+/).filter(Boolean) };
}

async function showSkillHistory(item, box) {
  if (box.childNodes.length) { box.innerHTML = ""; return; }
  try {
    const out = await api("GET", "/platform/v1/catalog/skills/" + encodeURIComponent(item.name) + "/reviews");
    const labels = { "skill.submit": "提交审核", "skill.approve": "批准", "skill.reject": "拒绝/撤销", "skill.rollout": "调整灰度", "skill.enable": "启用", "skill.disable": "停用" };
    if (!out.events.length) box.appendChild(el("div", "hint", "还没有审核记录。"));
    out.events.forEach((ev) => {
      const d = ev.detail || {};
      const extra = d.reason ? "：" + d.reason : (d.note ? "：" + d.note : (d.after ? "：" + rolloutText(d.after) : ""));
      box.appendChild(el("div", "hint", (ev.at || "").slice(0, 16).replace("T", " ") + " · " + (ev.actor || "-") + " " + (labels[ev.action] || ev.action) + extra));
    });
  } catch (e) { toast("读取审核记录失败: " + e.message, true); }
}

function renderSkills() {
  const grid = $("skill-list");
  grid.innerHTML = "";
  if (!state.skills.length) {
    grid.appendChild(el("div", "hint", "部署里没有发现 skill。"));
    return;
  }
  const base = "/platform/v1/catalog/skills/";
  state.skills.forEach((item) => {
    const review = item.review;
    const url = base + encodeURIComponent(item.name);
    const panel = el("div", "panel");
    const top = el("div", "panel-top");
    top.appendChild(el("div", "panel-icon", initials(item.name)));
    const names = el("div");
    names.appendChild(el("div", "panel-name", item.name));
    names.appendChild(el("div", "panel-sub", (item.enabled ? "enabled" : "disabled") + (item.enabled && !skillUsable(item) ? " · 本租户不可用" : "")));
    top.appendChild(names);
    panel.appendChild(top);
    if (item.description) panel.appendChild(el("div", "panel-detail", item.description));

    const meta = el("div", "panel-foot");
    if (review) {
      meta.appendChild(el("span", "badge " + SKILL_STATE_BADGE[review.state], SKILL_STATE_LABEL[review.state] || review.state));
      if (review.state === "approved") meta.appendChild(el("span", "hint", "灰度：" + rolloutText(review.rollout)));
    } else {
      meta.appendChild(el("span", "badge archived", "未登记"));
    }
    panel.appendChild(meta);
    if (review) {
      let line = "";
      if (review.state === "pending") line = "提交人 " + (review.submitted_by || "-") + "，等待 owner 审批";
      else if (review.state === "rejected") line = "拒绝人 " + (review.reviewed_by || "-") + "：" + (review.reason || "未记录原因");
      else if (review.state === "approved") line = review.legacy ? "存量 skill（审核功能上线前已启用，按已批准处理）" : "批准人 " + (review.reviewed_by || "-");
      else line = "草稿，提交审核后才能启用";
      panel.appendChild(el("div", "panel-detail", line));
    } else {
      panel.appendChild(el("div", "panel-detail", "部署自带，尚未纳入平台审核；提交审核后由 owner 批准。"));
    }
    if (item.blocked_reason && review && review.state === "approved") {
      panel.appendChild(el("div", "panel-detail", item.blocked_reason));
    }

    const history = el("div");
    const foot = el("div", "panel-foot");
    const state_ = review ? review.state : "none";
    if (canWriteCatalog() && ["none", "draft", "rejected"].includes(state_)) {
      const b = el("button", "link-btn", "提交审核");
      b.onclick = () => {
        if (item.enabled && !confirm("提交审核后，批准之前 " + item.name + " 会在部署里被停用，所有 Agent 暂时用不了它。继续？")) return;
        skillAction(item.name + " 已提交审核（批准前已在部署里停用）", () => api("POST", url + "/submit", {}));
      };
      foot.appendChild(b);
    }
    if (canReviewSkills() && state_ === "pending") {
      const ok = el("button", "link-btn", "批准");
      ok.onclick = () => {
        const text = prompt("灰度范围：填 all 表示全部租户；填租户 slug（逗号分隔）表示本租户 + 这些租户；留空表示仅本租户。", "");
        if (text === null) return;
        skillAction(item.name + " 已批准", () => api("POST", url + "/approve", { rollout: parseRollout(text) }));
      };
      foot.appendChild(ok);
      const no = el("button", "link-btn danger", "拒绝");
      no.onclick = () => {
        const reason = prompt("拒绝原因（必填，提交人会看到）：");
        if (reason === null) return;
        if (!reason.trim()) { toast("拒绝必须写原因", true); return; }
        skillAction(item.name + " 已拒绝", () => api("POST", url + "/reject", { reason: reason }));
      };
      foot.appendChild(no);
    }
    if (canReviewSkills() && state_ === "approved") {
      const gray = el("button", "link-btn", "调整灰度");
      gray.onclick = () => {
        const text = prompt("灰度范围：填 all 表示全部租户；填租户 slug（逗号分隔）表示本租户 + 这些租户；留空表示仅本租户。", review.rollout.mode === "all" ? "all" : review.rollout.tenants.join(","));
        if (text === null) return;
        skillAction(item.name + " 灰度已更新（已发布的 Agent 重新发布后生效）", () => api("PUT", url + "/rollout", parseRollout(text)));
      };
      foot.appendChild(gray);
      const revoke = el("button", "link-btn danger", "撤销批准");
      revoke.onclick = () => {
        const reason = prompt("撤销原因（必填，会写进审计）：");
        if (reason === null) return;
        if (!reason.trim()) { toast("撤销必须写原因", true); return; }
        skillAction(item.name + " 已撤销批准", () => api("POST", url + "/reject", { reason: reason }));
      };
      foot.appendChild(revoke);
    }
    if (review) {
      const h = el("button", "link-btn", "审核记录");
      h.onclick = () => showSkillHistory(item, history);
      foot.appendChild(h);
    }
    const spacer = el("span");
    spacer.style.flex = "1";
    foot.appendChild(spacer);
    if (review && review.state === "approved") {
      const toggle = el("button", "switch" + (item.enabled ? " on" : ""));
      toggle.onclick = () => skillAction(item.name + " 已" + (item.enabled ? "停用" : "启用"), () => api("PUT", url, { enabled: !item.enabled }));
      foot.appendChild(toggle);
    }
    panel.appendChild(foot);
    panel.appendChild(history);
    grid.appendChild(panel);
  });
}

function renderKnowledge() {
  const grid = $("knowledge-list");
  grid.innerHTML = "";
  if (!state.knowledge.length) {
    grid.appendChild(el("div", "hint", "还没有知识库。新建一个，把 provider 的 dataset id 登记进来，Agent 就能按名字绑定它。"));
    return;
  }
  state.knowledge.forEach((item) => {
    const panel = el("div", "panel");
    const top = el("div", "panel-top");
    top.appendChild(el("div", "panel-icon", initials(item.name)));
    const names = el("div");
    names.appendChild(el("div", "panel-name", item.display_name || item.name));
    names.appendChild(el("div", "panel-sub",
      (item.provider || "provider") + " · " + item.dataset_id
      + " · " + item.bound_agents + " 个 Agent 绑定"));
    top.appendChild(names);
    panel.appendChild(top);
    if (item.description) panel.appendChild(el("div", "panel-detail", item.description));
    const foot = el("div", "panel-foot");
    foot.appendChild(el("span", "badge " + (item.enabled ? "ok" : "err"), item.enabled ? "enabled" : "disabled"));
    const spacer = el("span");
    spacer.style.flex = "1";
    foot.appendChild(spacer);
    const toggle = el("button", "switch" + (item.enabled ? " on" : ""));
    toggle.onclick = async () => {
      try {
        await api("PUT", "/platform/v1/catalog/knowledge-bases/" + encodeURIComponent(item.name),
          { enabled: !item.enabled });
        toast(item.name + " 已" + (item.enabled ? "停用" : "启用"));
        await loadCatalogs(); renderKnowledge();
      } catch (e) { toast("切换失败: " + e.message, true); }
    };
    foot.appendChild(toggle);
    panel.appendChild(foot);
    grid.appendChild(panel);
  });
}

function addKnowledgeForm() {
  openForm("新建知识库", [
    { key: "name", label: "名称", placeholder: "handbook" },
    { key: "display_name", label: "显示名", placeholder: "员工手册", hint: "可留空" },
    { key: "dataset_id", label: "Dataset ID", placeholder: "ragflow-dataset-1", hint: "provider 的 scope id" },
    { key: "provider", label: "Provider", options: ["ragflow", "lightrag", "qdrant", "milvus"] },
    { key: "description", label: "描述", placeholder: "这个知识库放什么", hint: "可留空" },
  ], async (v) => {
    const body = {
      name: v.name,
      display_name: v.display_name || null,
      dataset_id: v.dataset_id,
      provider: v.provider || "ragflow",
      description: v.description || null,
      enabled: true,
    };
    const out = await api("POST", "/platform/v1/catalog/knowledge-bases", body);
    toast("已登记: " + out.knowledge_base.name);
    await loadCatalogs(); renderKnowledge();
  });
}

/* ------------------------------ alerts (R-5.6) ------------------------------ */

const ALERT_STATE_LABEL = { ok: "正常", warning: "警告", critical: "严重", no_data: "样本不足", disabled: "未启用" };
const ALERT_STATE_BADGE = { ok: "ok", warning: "warn", critical: "err", no_data: "mute", disabled: "mute" };

function alertValueText(item) {
  if (item.value === null || item.value === undefined) return "—";
  return item.unit === "ratio" ? (item.value * 100).toFixed(1) + "%" : String(item.value);
}

function alertThresholdText(item) {
  const fmt = (n) => (item.unit === "ratio" ? (n * 100).toFixed(0) + "%" : String(n));
  return "警告 ≥ " + fmt(item.thresholds.warning) + " · 严重 ≥ " + fmt(item.thresholds.critical);
}

function windowText(seconds) {
  return seconds % 3600 === 0 ? seconds / 3600 + " 小时" : Math.round(seconds / 60) + " 分钟";
}

function renderAlertRules(alerts) {
  const grid = $("alerts-rules");
  grid.innerHTML = "";
  alerts.forEach((item) => {
    const panel = el("div", "panel alert-card " + (item.firing ? "firing " + item.state : ""));
    const top = el("div", "panel-top");
    const names = el("div");
    names.appendChild(el("div", "panel-name", item.title));
    names.appendChild(el("div", "alert-thresholds", alertThresholdText(item)));
    top.appendChild(names);
    const spacer = el("span");
    spacer.style.flex = "1";
    top.appendChild(spacer);
    top.appendChild(el("span", "badge " + ALERT_STATE_BADGE[item.state], ALERT_STATE_LABEL[item.state] || item.state));
    panel.appendChild(top);
    panel.appendChild(el("div", "alert-value", alertValueText(item)));
    panel.appendChild(el("div", "alert-msg", item.message));
    if (item.examples && item.examples.length) {
      const list = el("ul", "alert-examples");
      item.examples.forEach((example) => {
        const who = example.agent + (example.tool ? " · " + example.tool : "");
        list.appendChild(el("li", "", who + "：" + example.reason));
      });
      panel.appendChild(list);
    }
    grid.appendChild(panel);
  });
}

function renderAlertTimeline(runs, windowSeconds) {
  const box = $("alerts-timeline");
  box.innerHTML = "";
  const buckets = runs.timeline || [];
  const peak = Math.max(1, ...buckets.map((b) => b.succeeded + b.failed + b.interrupted));
  const chart = el("div", "timeline");
  const axis = el("div", "timeline-x");
  buckets.forEach((bucket) => {
    const total = bucket.succeeded + bucket.failed + bucket.interrupted;
    const col = el("div", "timeline-col");
    col.title = new Date(bucket.start).toLocaleTimeString() + "：成功 " + bucket.succeeded
      + " / 失败 " + bucket.failed + " / interrupted " + bucket.interrupted;
    const bar = el("div", "timeline-bar");
    bar.style.height = (total / peak) * 100 + "%";
    ["succeeded", "failed", "interrupted"].forEach((key) => {
      if (!bucket[key]) return;
      const seg = el("span", key);
      seg.style.height = (bucket[key] / total) * 100 + "%";
      bar.appendChild(seg);
    });
    col.appendChild(bar);
    chart.appendChild(col);
    axis.appendChild(el("span", "", new Date(bucket.start).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })));
  });
  box.appendChild(chart);
  box.appendChild(axis);
  const legend = el("div", "timeline-legend");
  [["succeeded", "#2fbf8f", "成功"], ["failed", "var(--danger)", "失败"], ["interrupted", "#e0a02b", "interrupted"]].forEach(([, color, label]) => {
    const item = el("span", "", label);
    const dot = el("i");
    dot.style.background = color;
    item.prepend(dot);
    legend.appendChild(item);
  });
  legend.appendChild(el("span", "", "统计窗口 " + windowText(windowSeconds)
    + (runs.timeline_truncated ? "（行数过多，图表为近似）" : "")));
  box.appendChild(legend);
}

function kvRow(label, value) {
  const row = el("div", "kv-row");
  row.appendChild(el("span", "", label));
  row.appendChild(el("b", "", value));
  return row;
}

function renderAlertSide(board) {
  const agents = $("alerts-agents");
  agents.innerHTML = "";
  const top = board.runs.top_failing_agents || [];
  if (!top.length) agents.appendChild(el("div", "hint", "窗口内没有失败或 interrupted 的 run。"));
  top.forEach((a) => {
    agents.appendChild(kvRow(a.agent, "失败 " + a.failed + " · interrupted " + a.interrupted + " / 共 " + a.total));
  });

  const side = $("alerts-budget");
  side.innerHTML = "";
  const budget = board.budget || {};
  if (budget.enabled) {
    const state = board.alerts.find((a) => a.rule === "budget_usage");
    const meter = el("div", "meter");
    const fill = el("div", "meter-fill " + (state ? state.state : ""));
    fill.style.width = Math.min(100, budget.ratio * 100) + "%";
    meter.appendChild(fill);
    side.appendChild(meter);
    side.appendChild(kvRow("已结算 / 在途预留 / 额度",
      formatTokens(budget.charged) + " / " + formatTokens(budget.reserved) + " / " + formatTokens(budget.limit)));
    side.appendChild(kvRow("还能预留", formatTokens(budget.available)));
  } else {
    side.appendChild(el("div", "hint", "预算账本未启用（PLATFORM_DAILY_TOKEN_QUOTA=0）。"));
  }
  const conf = board.confirmations || {};
  side.appendChild(kvRow("确认请求 / 超时 / 发送失败", conf.total + " / " + conf.timed_out + " / " + conf.send_failed));
}

async function loadAlerts() {
  let board = null;
  try {
    board = await api("GET", "/platform/v1/alerts/dashboard");
  } catch (e) {
    toast("加载告警看板失败: " + e.message, true);
    return;
  }
  state.alertBoard = board;
  const badge = $("alerts-state");
  badge.className = "badge " + ALERT_STATE_BADGE[board.state];
  badge.textContent = ALERT_STATE_LABEL[board.state] || board.state;

  const runs = board.runs;
  const strip = $("alerts-stats");
  const fragment = document.createDocumentFragment();
  [
    [String(board.alerts.filter((a) => a.firing).length), "触发中的告警"],
    [String(runs.finished), "已结束 run（" + windowText(board.window_seconds) + "）"],
    [runs.failure_rate === null ? "—" : (runs.failure_rate * 100).toFixed(1) + "%", "失败率"],
    [String(runs.in_flight.queued + runs.in_flight.running), "在途 run"],
    [board.budget.enabled ? (board.budget.ratio * 100).toFixed(0) + "%" : "—", "预算占用"],
  ].forEach(([value, label]) => {
    const box = el("div", "stat");
    box.appendChild(el("div", "stat-value", value));
    box.appendChild(el("div", "stat-label", label));
    fragment.appendChild(box);
  });
  strip.replaceChildren(fragment);

  renderAlertRules(board.alerts);
  renderAlertTimeline(runs, board.window_seconds);
  renderAlertSide(board);
  renderAlertsCount(board.alerts);
}

function renderAlertsCount(alerts) {
  const firing = alerts.filter((a) => a.firing);
  const badge = $("alerts-count");
  badge.hidden = firing.length === 0;
  badge.textContent = String(firing.length);
  badge.className = "rail-count" + (firing.some((a) => a.state === "critical") ? "" : " warn");
}

async function refreshAlertsCount() {
  try {
    const data = await api("GET", "/platform/v1/alerts");
    renderAlertsCount(data.alerts);
  } catch (e) {
    $("alerts-count").hidden = true;
  }
}

/* ------------------------------ traces ------------------------------ */

function traceQuery() {
  const params = new URLSearchParams();
  const filter = state.traceFilter;
  if (filter.kind) params.set("kind", filter.kind);
  if (filter.status) params.set("status", filter.status);
  if (filter.window) {
    const hours = Number(filter.window);
    params.set("since", new Date(Date.now() - hours * 3600 * 1000).toISOString());
  }
  const query = params.toString();
  return query ? "?" + query : "";
}

function renderTraceStats() {
  const strip = $("trace-stats");
  const data = state.traceOverview || {};
  const duration = data.duration_ms || {};
  const tokens = data.tokens || {};
  const fragment = document.createDocumentFragment();
  const items = [
    [String(data.traces || 0), "调用链"],
    [String(data.runs || 0), "运行"],
    [String(data.errors || 0), "失败 span"],
    [formatTokens(tokens.total), "token"],
    [(duration.p95 || 0) + " ms", "p95 耗时"],
    [String(data.spans || 0), "span"],
  ];
  items.forEach(([value, label]) => {
    const box = el("div", "stat");
    box.appendChild(el("div", "stat-value", value));
    box.appendChild(el("div", "stat-label", label));
    fragment.appendChild(box);
  });
  strip.replaceChildren(fragment);
}

async function loadTraces() {
  let data = {};
  try {
    data = await api("GET", "/platform/v1/traces" + traceQuery());
    state.traces = data.traces || [];
    state.traceOverview = data.overview || null;
  } catch (e) {
    state.traces = [];
    state.traceOverview = null;
    toast("加载调用链失败: " + e.message, true);
  }
  renderTraceStats();

  const grid = $("trace-list");
  grid.innerHTML = "";
  if (!state.traces.length) {
    grid.appendChild(el("div", "hint", "还没有记录。发一次对话就会出现在这里。"));
    return;
  }
  state.traces.forEach((trace) => {
    const panel = el("div", "panel");
    const top = el("div", "panel-top");
    top.appendChild(el("div", "panel-icon", "#"));
    const names = el("div");
    names.appendChild(el("div", "panel-name", trace.trace_id.slice(0, 12)));
    names.appendChild(el("div", "panel-sub",
      (trace.agent_name || "-") + " · " + trace.span_count + " 个 span · "
      + (trace.duration_ms || 0) + " ms"));
    top.appendChild(names);
    panel.appendChild(top);

    const kinds = Object.entries(trace.kinds || {})
      .map(([kind, count]) => kind + " " + count).join(" · ");
    if (kinds) panel.appendChild(el("div", "panel-detail", kinds));

    const foot = el("div", "panel-foot");
    if (trace.run_status) {
      foot.appendChild(el("span", "badge " + (trace.run_status === "error" ? "err" : "ok"), trace.run_status));
    }
    if (trace.tokens && trace.tokens.total) {
      foot.appendChild(el("span", "hint", formatTokens(trace.tokens.total) + " token"));
    }
    if (trace.error_count) {
      foot.appendChild(el("span", "badge err", trace.error_count + " 失败"));
    }
    const spacer = el("span");
    spacer.style.flex = "1";
    foot.appendChild(spacer);
    const open = el("button", "link-btn", "查看链路");
    if (trace.kinds?.run && canWriteCatalog()) {
      const lf = el("button", "link-btn", "Langfuse");
      lf.onclick = () => showObservations(true, trace.trace_id);
      foot.append(lf);
    }
    open.onclick = () => openTrace(trace);
    foot.appendChild(open);
    panel.appendChild(foot);
    grid.appendChild(panel);
  });
}

async function openMetrics() {
  const drawer = $("drawer");
  drawer.innerHTML = "";
  const head = el("div", "drawer-head");
  head.appendChild(el("div", "drawer-title", "指标 (Prometheus)"));
  const right = el("div", "panel-foot");
  const close = el("button", "btn sm ghost", "关闭");
  close.onclick = closeDrawer;
  right.appendChild(close);
  head.appendChild(right);
  drawer.appendChild(head);

  const body = el("div", "drawer-body");
  body.appendChild(el("div", "hint", "指标按租户统计，抓取时带上 X-Platform-Tenant 与 X-Platform-User。"));
  const pre = el("pre", "metrics-pre", "加载中…");
  body.appendChild(pre);
  drawer.appendChild(body);
  $("drawer-veil").hidden = false;
  drawer.classList.remove("hidden");

  try {
    const text = await api("GET", "/platform/v1/metrics");
    pre.textContent = typeof text === "string" ? text : JSON.stringify(text, null, 2);
  } catch (e) {
    pre.textContent = "加载失败: " + e.message;
  }
}

async function openTrace(trace) {
  const drawer = $("drawer");
  drawer.innerHTML = "";
  const head = el("div", "drawer-head");
  head.appendChild(el("div", "drawer-title", "调用链 " + trace.trace_id.slice(0, 12)));
  const right = el("div", "panel-foot");
  const close = el("button", "btn sm ghost", "关闭");
  close.onclick = closeDrawer;
  right.appendChild(close);
  head.appendChild(right);
  drawer.appendChild(head);

  const body = el("div", "drawer-body");

  const summary = el("div", "panel-foot");
  summary.appendChild(el("span", "hint", (trace.agent_name || "-") + " · "
    + trace.span_count + " 个 span · " + (trace.duration_ms || 0) + " ms"));
  if (trace.tokens && trace.tokens.total) {
    summary.appendChild(el("span", "hint", formatTokens(trace.tokens.total) + " token"));
  }
  if (trace.error_count) {
    summary.appendChild(el("span", "badge err", trace.error_count + " 失败"));
  }
  body.appendChild(summary);

  // A waterfall: every span drawn against the slowest one, so the shape of
  // the call chain is readable at a glance.
  const durations = trace.spans
    .map((span) => span.duration_ms)
    .filter((value) => typeof value === "number");
  const slowest = durations.length ? Math.max.apply(null, durations) : 0;
  const waterfall = el("div", "trace-waterfall");
  trace.spans.forEach((span) => {
    const row = el("div", "wf-row");
    row.appendChild(el("div", "trace-kind", span.kind));
    const track = el("div", "wf-track");
    const bar = el("div", "wf-bar"
      + (span.status === "error" ? " err" : "")
      + (span.kind === "run" ? " run" : ""));
    const ratio = slowest && typeof span.duration_ms === "number"
      ? Math.max(0.02, span.duration_ms / slowest) : 0.02;
    bar.style.width = Math.round(ratio * 100) + "%";
    track.appendChild(bar);
    row.appendChild(track);
    row.appendChild(el("div", "wf-dur", span.duration_ms != null ? span.duration_ms + " ms" : ""));
    waterfall.appendChild(row);

    const detail = span.detail || {};
    const text = JSON.stringify(detail);
    if (text && text !== "{}") {
      const note = el("div", "hint", text.slice(0, 400));
      note.style.padding = "0 0 6px 60px";
      waterfall.appendChild(note);
    }
  });
  body.appendChild(waterfall);

  drawer.appendChild(body);
  $("drawer-veil").hidden = false;
  drawer.classList.remove("hidden");
}
/* ------------------------------ forms ------------------------------ */

function openForm(title, fields, onSubmit) {
  const overlay = $("wizard");
  overlay.innerHTML = "";
  const box = el("div", "wizard");

  const head = el("div", "wizard-head");
  head.appendChild(el("h2", "wizard-title", title));
  head.appendChild(el("p", "wizard-sub", "提交后立即下发到 DeerFlow，无需重启网关。"));
  box.appendChild(head);

  const body = el("div", "wizard-body");
  fields.forEach((field) => {
    const label = el("label", "field");
    const caption = el("span", null, field.label);
    if (field.hint) {
      const em = el("em", null, field.hint);
      caption.appendChild(em);
    }
    label.appendChild(caption);
    let input;
    if (field.options) {
      input = el("select");
      field.options.forEach((opt) => {
        const option = el("option", null, opt);
        option.value = opt;
        input.appendChild(option);
      });
    } else {
      input = el("input");
      input.placeholder = field.placeholder || "";
    }
    input.id = "form-" + field.key;
    label.appendChild(input);
    body.appendChild(label);
  });
  box.appendChild(body);

  const foot = el("div", "wizard-foot");
  const cancel = el("button", "btn ghost", "取消");
  cancel.onclick = closeWizard;
  foot.appendChild(cancel);
  foot.appendChild(el("span", "spacer"));
  const submit = el("button", "btn primary", "加入并下发");
  submit.onclick = async () => {
    const values = {};
    fields.forEach((field) => {
      const node = $("form-" + field.key);
      values[field.key] = node ? node.value.trim() : "";
    });
    try {
      await onSubmit(values);
      closeWizard();
    } catch (e) {
      toast(e.message, true);
    }
  };
  foot.appendChild(submit);
  box.appendChild(foot);

  overlay.appendChild(box);
  overlay.classList.remove("hidden");
}

function addModelForm() {
  openForm("加入模型", [
    { key: "name", label: "名称", placeholder: "my-model" },
    { key: "provider", label: "厂商", options: ["openai-compatible", "deepseek", "openai", "anthropic", "moonshot-cn", "doubao"] },
    { key: "model", label: "模型名", placeholder: "deepseek-chat" },
    { key: "base_url", label: "端点", placeholder: "https://api.example.com/v1", hint: "可留空" },
    { key: "secret_ref", label: "密钥环境变量", placeholder: "DEEPSEEK_API_KEY", hint: "只存变量名" },
  ], async (v) => {
    const body = {
      name: v.name,
      provider: v.provider,
      model: v.model,
      base_url: v.base_url || null,
      secret_ref: v.secret_ref || null,
      enabled: true,
      capabilities: {},
    };
    const out = await api("POST", "/platform/v1/catalog/models", body);
    toast("已下发: " + (out.pushed || []).join(", "));
    await loadCatalogs(); renderModels();
  });
}

function addMcpForm() {
  openForm("接入 MCP", [
    { key: "installation_id", label: "安装 ID", placeholder: "platform-echo" },
    { key: "transport", label: "传输", options: ["stdio", "http", "sse"] },
    { key: "command", label: "命令", placeholder: "python", hint: "stdio 用" },
    { key: "args", label: "参数", placeholder: "/app/mcp/x/server.py", hint: "空格分隔" },
    { key: "url", label: "URL", placeholder: "https://example.com/mcp", hint: "http/sse 用" },
  ], async (v) => {
    const body = {
      installation_id: v.installation_id,
      transport: v.transport,
      command: v.transport === "stdio" ? v.command || null : null,
      args: v.args ? v.args.split(/\\s+/) : [],
      url: v.transport === "stdio" ? null : v.url || null,
      enabled: true,
    };
    const out = await api("POST", "/platform/v1/catalog/mcp", body);
    toast("已下发: " + (out.pushed || []).join(", "));
    await loadCatalogs(); renderMcp();
  });
}

async function syncEverything(message) {
  try {
    const out = await api("POST", "/platform/v1/catalog/sync");
    const models = (out.models && out.models.pushed) || [];
    const mcp = (out.mcp && out.mcp.pushed) || [];
    const skills = (out.skills && out.skills.pushed) || [];
    toast(message + " — 模型 " + models.length + "，MCP " + mcp.length + "，Skill " + skills.length);
    await loadCatalogs();
    if (state.view === "models") renderModels();
    if (state.view === "mcp") renderMcp();
    if (state.view === "skills") renderSkills();
  } catch (e) {
    toast("同步失败: " + e.message, true);
  }
}

/* ------------------------------ wiring ------------------------------ */

document.querySelectorAll(".rail-item").forEach((button) => {
  button.onclick = () => switchView(button.dataset.view);
});

$("new-agent").onclick = () => openWizard();
$("empty-create").onclick = () => {
  if (!state.agents.length) return openWizard();
  state.filter = $("global-search").value = "";
  state.status = "all";
  renderAgents();
};
$("add-model").onclick = () => addModelForm();
$("add-mcp").onclick = () => addMcpForm();

$("add-knowledge").onclick = () => addKnowledgeForm();
$("sync-models").onclick = () => syncEverything("模型已同步");
$("sync-mcp").onclick = () => syncEverything("MCP 已同步");
$("sync-skills").onclick = () => syncEverything("Skill 已同步");
$("reload-traces").onclick = () => loadTraces();
$("reload-alerts").onclick = () => loadAlerts();
$("login-button") && ($("login-button").onclick = () => {
  // The identity provider always redirects to /. Restore only this known local view.
  try {
    if (location.hash === "#traces/langfuse") sessionStorage.setItem("returnToLangfuse", "1");
    else sessionStorage.removeItem("returnToLangfuse");
  } catch { /* Storage may be unavailable in private browsing. */ }
  window.location.href = "/platform/v1/auth/login";
});
$("logout-link") && ($("logout-link").onclick = async (event) => {
  event.preventDefault();
  try {
    await api("POST", "/platform/v1/auth/logout");
  } catch (e) { /* the session may already be gone */ }
  window.location.href = "/";
});
$("open-metrics").onclick = () => openMetrics();
["trace-kind", "trace-status", "trace-window"].forEach((id) => {
  const node = $(id);
  if (!node) return;
  node.onchange = () => {
    state.traceFilter = {
      kind: $("trace-kind").value,
      status: $("trace-status").value,
      window: $("trace-window").value,
    };
    loadTraces();
  };
});

$("global-search").addEventListener("input", (ev) => {
  state.filter = ev.target.value.trim();
  if (state.view !== "agents") switchView("agents");
  else renderAgents();
});

document.querySelectorAll("[data-icon],.rail-item").forEach(b => b.prepend(icon(b.dataset.icon || b.dataset.view)));
function showNav(open) {
  $("rail").classList.toggle("shown", open);
  $("nav-veil").hidden = !open;
}
$("nav-open").onclick = () => showNav(true);
$("nav-veil").onclick = () => showNav(false);
$("drawer-veil").onclick = closeDrawer;
$("agent-sort").onchange = renderAgents;
for (const mode of ["grid","list"]) {
  $(mode+"-mode").onclick = () => {
    $("agent-grid").classList.toggle("listing",mode==="list");
    $("grid-mode").setAttribute("aria-pressed",mode==="grid");
    $("list-mode").setAttribute("aria-pressed",mode==="list");
  };
}
$("rail-search").onclick = () => {
  if (state.view !== "agents") switchView("agents");
  $("global-search").focus();
};
document.addEventListener("keydown", ev => {
  if (ev.key === "Escape") {
    if (!$("wizard").classList.contains("hidden")) closeWizard();
    else if (!$("drawer").classList.contains("hidden")) closeDrawer();
    else showNav(false);
  }
  if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "k") {
    ev.preventDefault();
    $("rail-search").click();
  }
});
$("reload").onclick = async () => {
  $("reload").disabled = true;
  try {
    if (state.view === "lab") { labReport = modelReport = null; return await loadLab(); }
    await Promise.all([loadCatalogs(),loadAgents()]);
    switchView(state.view);
  } finally { $("reload").disabled = false; }
};
for (const tab of labTabs) {
  $("lab-"+tab).onclick = () => loadLab(tab);
}
setupLabPlan();
$("import-lab").onclick = () => $("lab-file").click();
$("lab-file").onchange = importLab;
(async function boot() {
  // Only the FastAPI-hosted console exposes Swagger on the same origin.
  fetch("/openapi.json", {method:"HEAD"}).then(r => {
    if (r.ok && r.headers.get("content-type")?.includes("application/json")) $("api-docs").hidden = false;
  }).catch(() => {});
  await loadIdentity();
  if (!$("login-screen").classList.contains("hidden")) return;
  for (const id of ["add-model","add-mcp","add-knowledge","sync-models","sync-mcp","sync-skills","add-binding"]) {
    $(id).hidden = !canWriteCatalog();
  }
  if (location.hash === "#lab/jobs") labTab = "jobs";
  let langfuse = location.hash === "#traces/langfuse";
  try {
    if (!location.hash && sessionStorage.getItem("returnToLangfuse") === "1") langfuse = true;
    sessionStorage.removeItem("returnToLangfuse");
  } catch { /* Direct hash navigation still works. */ }
  if (langfuse) $("lf-view").hidden = false;
  const view = langfuse ? "traces" : location.hash === "#lab/jobs" ? "lab" : location.hash.slice(1);
  if (Object.hasOwn(VIEW_META,view) && view !== "agents") switchView(view);
  await Promise.all([loadCatalogs(),loadAgents()]);
  if (!["lab","channels","logs","traces","alerts"].includes(state.view)) switchView(state.view);
  refreshAlertsCount();
  setInterval(() => {
    if (document.hidden) return;
    if (state.view === "alerts") loadAlerts(); else refreshAlertsCount();
  }, 30000);
  setInterval(() => { if (state.view === "agents" && !document.hidden) renderStats(); }, 20000);
})();

/* ------------------------------ binding editor ------------------------------ */

function effectiveBinding(definition) {
  const wantedMcp = (definition.mcp && definition.mcp.installations) || null;
  const wantedSkills = (definition.skills && definition.skills.enabled) || null;
  const mcp = wantedMcp === null
    ? state.mcp.filter((s) => s.enabled !== false).map((s) => s.installation_id)
    : wantedMcp.filter((id) => {
        const row = state.mcp.find((s) => s.installation_id === id);
        return row && row.enabled !== false;
      });
  const skills = wantedSkills === null
    ? state.skills.filter(skillUsable).map((s) => s.name)
    : wantedSkills.filter((name) => {
        const row = state.skills.find((s) => s.name === name);
        return row && skillUsable(row);
      });
  const wantedKnowledge = (definition.knowledge && definition.knowledge.bases) || null;
  const knowledge = wantedKnowledge === null
    ? state.knowledge.filter((k) => k.enabled !== false).map((k) => k.name)
    : wantedKnowledge.filter((name) => {
        const row = state.knowledge.find((k) => k.name === name);
        return row && row.enabled !== false;
      });
  return { mcp: mcp, skills: skills, knowledge: knowledge };
}

function openBindingEditor(agent) {
  const definition = agent.definition || {};
  const chosenMcp = new Set((definition.mcp && definition.mcp.installations) || []);
  const chosenSkills = new Set((definition.skills && definition.skills.enabled) || []);
  const chosenKnowledge = new Set((definition.knowledge && definition.knowledge.bases) || []);

  const overlay = $("wizard");
  overlay.innerHTML = "";
  const box = el("div", "wizard");

  const head = el("div", "wizard-head");
  head.appendChild(el("h2", "wizard-title", "编辑能力绑定 · " + agent.name));
  head.appendChild(el("p", "wizard-sub",
    "白名单与部署启停状态取交集。停用的项无法被 Agent 使用，保存时会被拒绝。"));
  box.appendChild(head);

  const body = el("div", "wizard-body");

  function renderPicks() {
    body.innerHTML = "";

    body.appendChild(el("div", "field", "MCP server"));
    const mcpList = el("div", "pick-list");
    mcpList.id = "edit-mcp-picks";
    state.mcp.forEach((item) => {
      const usable = item.enabled !== false;
      const on = chosenMcp.has(item.installation_id);
      const pick = el("div", "pick" + (on ? " on" : "") + (usable ? "" : " off"));
      pick.appendChild(el("span", "pick-box", on ? "✓" : ""));
      const text = el("div", "pick-text");
      text.appendChild(el("div", "pick-name", item.installation_id));
      text.appendChild(el("div", "pick-desc",
        usable ? item.transport : item.transport + "（已停用）"));
      pick.appendChild(text);
      if (usable) {
        pick.onclick = () => {
          if (chosenMcp.has(item.installation_id)) chosenMcp.delete(item.installation_id);
          else chosenMcp.add(item.installation_id);
          renderPicks();
        };
      }
      mcpList.appendChild(pick);
    });
    body.appendChild(mcpList);

    body.appendChild(el("div", "field", "Skill"));
    const skillList = el("div", "pick-list");
    skillList.id = "edit-skill-picks";
    state.skills.forEach((item) => {
      const usable = skillUsable(item);
      const on = chosenSkills.has(item.name);
      const pick = el("div", "pick" + (on ? " on" : "") + (usable ? "" : " off"));
      pick.appendChild(el("span", "pick-box", on ? "✓" : ""));
      const text = el("div", "pick-text");
      text.appendChild(el("div", "pick-name", item.name));
      text.appendChild(el("div", "pick-desc",
        usable ? (item.description || "") : (item.blocked_reason || "已在 Skill 中心停用")));
      pick.appendChild(text);
      if (usable) {
        pick.onclick = () => {
          if (chosenSkills.has(item.name)) chosenSkills.delete(item.name);
          else chosenSkills.add(item.name);
          renderPicks();
        };
      }
      skillList.appendChild(pick);
    });
    body.appendChild(skillList);

    body.appendChild(el("div", "field", "知识库"));
    const kbList = el("div", "pick-list");
    kbList.id = "edit-knowledge-picks";
    state.knowledge.forEach((item) => {
      const usable = item.enabled !== false;
      const on = chosenKnowledge.has(item.name);
      const pick = el("div", "pick" + (on ? " on" : "") + (usable ? "" : " off"));
      pick.appendChild(el("span", "pick-box", on ? "✓" : ""));
      const text = el("div", "pick-text");
      text.appendChild(el("div", "pick-name", item.display_name || item.name));
      text.appendChild(el("div", "pick-desc",
        usable ? (item.description || item.dataset_id) : "已在知识库中心停用"));
      pick.appendChild(text);
      if (usable) {
        pick.onclick = () => {
          if (chosenKnowledge.has(item.name)) chosenKnowledge.delete(item.name);
          else chosenKnowledge.add(item.name);
          renderPicks();
        };
      }
      kbList.appendChild(pick);
    });
    body.appendChild(kbList);
  }

  renderPicks();
  box.appendChild(body);

  const foot = el("div", "wizard-foot");
  const cancel = el("button", "btn ghost", "取消");
  cancel.onclick = closeWizard;
  foot.appendChild(cancel);
  foot.appendChild(el("span", "spacer"));
  const save = el("button", "btn primary", "保存并重新发布");
  save.onclick = async () => {
    const next = JSON.parse(JSON.stringify(definition));
    if (chosenMcp.size) next.mcp = { installations: Array.from(chosenMcp) };
    else delete next.mcp;
    if (chosenSkills.size) next.skills = { enabled: Array.from(chosenSkills) };
    else delete next.skills;
    if (chosenKnowledge.size) next.knowledge = { bases: Array.from(chosenKnowledge) };
    else delete next.knowledge;

    try {
      await api("PUT", "/platform/v1/agents/" + agent.name, next);
      closeWizard();
      toast("绑定已更新并重新发布");
      await loadAgents();
      await loadCatalogs();
      openAgent(agent.name);
    } catch (e) {
      toast(e.message, true);
    }
  };
  foot.appendChild(save);
  box.appendChild(foot);

  overlay.appendChild(box);
  overlay.classList.remove("hidden");
}

/* --------------------------- tool confirmation --------------------------- */

const CONFIRM_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_.:\/-]*$/;
const CONFIRM_STATUS_LABEL = {
  pending: "待确认", approved: "已批准", rejected: "已拒绝", expired: "已超时",
  consumed: "已执行", send_failed: "卡片未送达（已拒绝）",
};

function describeConfirmation(policy) {
  if (!policy || (!(policy.tools || []).length && !(policy.tool_prefixes || []).length)) return "未启用";
  const parts = [];
  if ((policy.tools || []).length) parts.push("工具 " + policy.tools.join(", "));
  if ((policy.tool_prefixes || []).length) parts.push("前缀 " + policy.tool_prefixes.join(", "));
  const modeText = policy.mode === "refuse" ? " · 拒绝后重开" : policy.mode === "resume" ? " · 暂停恢复" : "";
  return parts.join("；") + " · " + (policy.timeout_seconds || 30) + "s 超时" + modeText;
}

function splitNames(text) {
  return String(text || "").split(/[\n,，;；]+/).map((part) => part.trim()).filter(Boolean);
}

// Mirrors ConfirmationPolicy in control-plane/app/schemas.py; the server
// stays the authority, this only saves a round trip and names the field.
function validateConfirmationForm(form) {
  const problems = [];
  const checkNames = (label, names, limit) => {
    if (names.length > limit) problems.push(label + "最多 " + limit + " 个，现在有 " + names.length + " 个");
    names.forEach((name) => {
      if (name.length > 128) problems.push(label + " “" + name.slice(0, 20) + "…” 超过 128 个字符");
      else if (!CONFIRM_NAME_RE.test(name)) {
        problems.push(label + " “" + name + "” 不合法：只能用字母、数字和 _ . : / -，不支持空格与通配符（前缀按“开头匹配”）");
      }
    });
  };
  const tools = Array.from(new Set(form.tools));
  const prefixes = Array.from(new Set(form.prefixes));
  checkNames("工具名", tools, 64);
  checkNames("前缀", prefixes, 32);
  if (!tools.length && !prefixes.length) problems.push("至少填一个工具名或前缀；要关闭二次确认请取消勾选“启用”");
  const seconds = Number(form.timeout);
  if (!Number.isInteger(seconds) || seconds < 5 || seconds > 300) problems.push("超时秒数必须是 5–300 的整数");
  if (form.prompt.trim().length > 500) problems.push("卡片文案最多 500 个字符，现在 " + form.prompt.trim().length + " 个");
  return { problems: problems, tools: tools, prefixes: prefixes, seconds: seconds };
}

async function openConfirmationEditor(agent) {
  let config = null;
  try {
    config = await api("GET", "/platform/v1/agents/" + encodeURIComponent(agent.name) + "/confirmation");
  } catch (e) {
    toast("读取二次确认配置失败: " + e.message, true);
    return;
  }
  const policy = config.confirmation;
  const writable = canWriteCatalog();

  const overlay = $("wizard");
  overlay.innerHTML = "";
  const box = el("div", "wizard");

  const head = el("div", "wizard-head");
  head.appendChild(el("h2", "wizard-title", "工具二次确认 · " + agent.name));
  head.appendChild(el("p", "wizard-sub",
    "命中的工具在飞书渠道的对话里被拦下，先发卡片给发言人。恢复模式：同一个 run 暂停等待，批准后用锁定的参数接着执行，拒绝或超时则不执行；"
    + "拒绝模式：先拒绝这一轮，批准后再开一轮。"
    + "控制台里的测试对话没有飞书会话，不会被拦截。保存后立即生效，不需要重新发布。"));
  box.appendChild(head);

  const body = el("div", "wizard-body");

  const enableRow = el("label", "field");
  const enable = el("input");
  enable.type = "checkbox";
  enable.id = "confirm-enabled";
  enable.checked = !!policy;
  enable.style.width = "auto";
  const enableText = el("span", null, "启用二次确认");
  const enableWrap = el("div", "panel-foot");
  enableWrap.append(enable, enableText);
  enableRow.appendChild(enableWrap);
  body.appendChild(enableRow);

  const fields = el("div", "field");
  fields.style.gap = "14px";
  fields.style.display = "flex";
  fields.style.flexDirection = "column";

  function field(labelText, hint, control) {
    const wrap = el("label", "field");
    const label = el("span", null, labelText);
    if (hint) label.appendChild(el("em", null, hint));
    wrap.append(label, control);
    return wrap;
  }

  const tools = el("textarea");
  tools.id = "confirm-tools";
  tools.rows = 3;
  tools.placeholder = "每行一个，例如\nbash\nwrite_file";
  tools.value = ((policy && policy.tools) || []).join("\n");
  fields.appendChild(field("工具名", "精确匹配，每行一个", tools));

  const prefixes = el("textarea");
  prefixes.id = "confirm-prefixes";
  prefixes.rows = 3;
  prefixes.placeholder = "每行一个，例如 MCP 安装前缀\nmcp_danger_";
  prefixes.value = ((policy && policy.tool_prefixes) || []).join("\n");
  fields.appendChild(field("工具名前缀", "开头匹配，不支持 *", prefixes));

  const timeout = el("input");
  timeout.id = "confirm-timeout";
  timeout.type = "number";
  timeout.min = "5";
  timeout.max = "300";
  timeout.step = "1";
  timeout.value = String((policy && policy.timeout_seconds) || config.default_timeout_seconds);
  fields.appendChild(field("等待点击的秒数", "5–300，超时自动拒绝", timeout));

  const modeLabels = { resume: "恢复（同一个 run 暂停并继续）", refuse: "拒绝后重开一轮（旧行为）" };
  const mode = el("select");
  mode.id = "confirm-mode";
  const inherited = config.default_mode || "refuse";
  [["", "跟随平台默认（" + (modeLabels[inherited] || inherited) + "）"], ["resume", modeLabels.resume],
    ["refuse", modeLabels.refuse]].forEach((pair) => {
    const option = el("option", null, pair[1]);
    option.value = pair[0];
    mode.appendChild(option);
  });
  mode.value = (policy && policy.mode) || "";
  fields.appendChild(field("确认方式", "中间件不支持暂停时自动退回“拒绝后重开”", mode));

  const prompt = el("textarea");
  prompt.id = "confirm-prompt";
  prompt.rows = 3;
  prompt.maxLength = 500;
  prompt.placeholder = config.default_prompt;
  prompt.value = (policy && policy.prompt) || "";
  fields.appendChild(field("卡片文案", "留空用默认文案，最多 500 字", prompt));
  body.appendChild(fields);

  const errors = el("div", "panel-detail");
  errors.id = "confirm-errors";
  errors.style.color = "var(--danger)";
  errors.style.whiteSpace = "pre-wrap";
  errors.hidden = true;
  body.appendChild(errors);

  function syncEnabled() {
    [tools, prefixes, timeout, mode, prompt].forEach((node) => { node.disabled = !enable.checked || !writable; });
  }
  enable.disabled = !writable;
  enable.onchange = syncEnabled;
  syncEnabled();
  if (!writable) {
    body.appendChild(el("div", "hint", "当前角色没有修改二次确认的权限（需要 owner 或 admin），这里只读。"));
  }

  body.appendChild(el("div", "field", "最近的确认记录"));
  const history = el("div", "pick-list");
  history.id = "confirm-history";
  history.appendChild(el("div", "hint", "加载中…"));
  body.appendChild(history);
  box.appendChild(body);

  api("GET", "/platform/v1/confirmations?agent=" + encodeURIComponent(agent.name)).then((rows) => {
    history.innerHTML = "";
    if (!rows || !rows.length) {
      history.appendChild(el("div", "hint", "还没有确认记录"));
      return;
    }
    rows.slice(0, 10).forEach((row) => {
      const item = el("div", "pick");
      const text = el("div", "pick-text");
      text.appendChild(el("div", "pick-name",
        row.tool_name + " · " + (CONFIRM_STATUS_LABEL[row.status] || row.status)));
      text.appendChild(el("div", "pick-desc",
        (row.created_at || "").replace("T", " ").slice(0, 19) + " · " + row.channel
        + (row.external_user_id ? " · " + row.external_user_id : "")));
      if (row.error) {
        const why = el("div", "pick-desc", "原因：" + row.error);
        why.style.color = "var(--danger)";
        text.appendChild(why);
      }
      item.appendChild(text);
      history.appendChild(item);
    });
  }).catch((e) => {
    history.innerHTML = "";
    history.appendChild(el("div", "hint", "读取确认记录失败：" + e.message));
  });

  const foot = el("div", "wizard-foot");
  const cancel = el("button", "btn ghost", "取消");
  cancel.onclick = closeWizard;
  foot.appendChild(cancel);
  foot.appendChild(el("span", "spacer"));
  const save = el("button", "btn primary", "保存");
  save.id = "confirm-save";
  save.disabled = !writable;
  save.onclick = async () => {
    let payload;
    if (!enable.checked) {
      payload = { confirmation: null };
    } else {
      const form = {
        tools: splitNames(tools.value),
        prefixes: splitNames(prefixes.value),
        timeout: timeout.value,
        prompt: prompt.value,
      };
      const checked = validateConfirmationForm(form);
      if (checked.problems.length) {
        errors.textContent = checked.problems.join("\n");
        errors.hidden = false;
        return;
      }
      const next = { tools: checked.tools, tool_prefixes: checked.prefixes, timeout_seconds: checked.seconds };
      if (mode.value) next.mode = mode.value;
      if (form.prompt.trim()) next.prompt = form.prompt.trim();
      payload = { confirmation: next };
    }
    errors.hidden = true;
    save.disabled = true;
    try {
      await api("PUT", "/platform/v1/agents/" + encodeURIComponent(agent.name) + "/confirmation", payload);
      closeWizard();
      toast(enable.checked ? "二次确认已保存，立即生效" : "二次确认已关闭");
      await loadAgents();
      openAgent(agent.name);
    } catch (e) {
      save.disabled = false;
      errors.textContent = "保存失败：" + e.message;
      errors.hidden = false;
    }
  };
  foot.appendChild(save);
  box.appendChild(foot);

  overlay.appendChild(box);
  overlay.classList.remove("hidden");
}

/* ------------------------------ authz (runtime) ------------------------------ */

const AUTHZ_ACTION_RE = /^[A-Za-z0-9][A-Za-z0-9_.:\/@*-]*$/;
const AUTHZ_EFFECT_LABEL = { allow: "允许", deny: "拒绝" };

function describeAuthz(policy) {
  if (!policy) return "未启用";
  const rules = policy.rules || [];
  const def = policy.default_effect || "deny";
  if (!rules.length) return "已启用 · 默认" + (AUTHZ_EFFECT_LABEL[def] || def) + "（无规则）";
  return "已启用 · 默认" + (AUTHZ_EFFECT_LABEL[def] || def) + " · " + rules.length + " 条规则";
}

function validateAuthzForm(form) {
  const problems = [];
  const checkNames = (label, names, limit, re) => {
    if (names.length > limit) problems.push(label + "最多 " + limit + " 个，现在有 " + names.length + " 个");
    names.forEach((name) => {
      if (name.length > 128) problems.push(label + " “" + name.slice(0, 20) + "…” 超过 128 个字符");
      else if (!re.test(name)) {
        problems.push(label + " “" + name + "” 不合法");
      }
    });
  };
  const actions = Array.from(new Set(form.actions));
  const prefixes = Array.from(new Set(form.prefixes));
  const skills = Array.from(new Set(form.skills));
  checkNames("工具名", actions, 64, AUTHZ_ACTION_RE);
  checkNames("前缀", prefixes, 32, AUTHZ_ACTION_RE);
  checkNames("Skill", skills, 64, /^[A-Za-z0-9][A-Za-z0-9_.:@/-]*$/);
  if (!actions.length && !prefixes.length && !skills.length) {
    problems.push("至少填一个工具名、前缀或 Skill；要关闭鉴权请取消勾选“启用”");
  }
  return { problems: problems, actions: actions, prefixes: prefixes, skills: skills };
}

async function openAuthzEditor(agent) {
  let config = null;
  try {
    config = await api("GET", "/platform/v1/agents/" + encodeURIComponent(agent.name) + "/authz");
  } catch (e) {
    toast("读取鉴权配置失败: " + e.message, true);
    return;
  }
  const policy = config.authz;
  const writable = canWriteCatalog();

  const overlay = $("wizard");
  overlay.innerHTML = "";
  const box = el("div", "wizard");

  const head = el("div", "wizard-head");
  head.appendChild(el("h2", "wizard-title", "运行时鉴权 · " + agent.name));
  head.appendChild(el("p", "wizard-sub",
    "在每次工具调用前判定 allow / deny，先于二次确认。拒绝时不发飞书卡片。"
    + "启用后默认拒绝未声明的工具（deny + allowlist）。Skill 灰度收窄会在调用时立即生效。"
    + "保存后立即生效，不需要重新发布；本字段不投影到 DeerFlow。"));
  box.appendChild(head);

  const body = el("div", "wizard-body");

  const enableRow = el("label", "field");
  const enable = el("input");
  enable.type = "checkbox";
  enable.id = "authz-enabled";
  enable.checked = !!policy;
  enable.style.width = "auto";
  const enableWrap = el("div", "panel-foot");
  enableWrap.append(enable, el("span", null, "启用运行时鉴权"));
  enableRow.appendChild(enableWrap);
  body.appendChild(enableRow);

  const fields = el("div", "field");
  fields.style.gap = "14px";
  fields.style.display = "flex";
  fields.style.flexDirection = "column";

  function field(labelText, hint, control) {
    const wrap = el("label", "field");
    const label = el("span", null, labelText);
    if (hint) label.appendChild(el("em", null, hint));
    wrap.append(label, control);
    return wrap;
  }

  const defaultEffect = el("select");
  defaultEffect.id = "authz-default-effect";
  [["deny", "拒绝（allowlist，推荐）"], ["allow", "允许（未命中规则放行）"]].forEach((pair) => {
    const option = el("option", null, pair[1]);
    option.value = pair[0];
    defaultEffect.appendChild(option);
  });
  defaultEffect.value = (policy && policy.default_effect) || config.default_effect || "deny";
  fields.appendChild(field("默认效果", "无规则命中时", defaultEffect));

  const firstRule = ((policy && policy.rules) || [])[0] || null;

  const actions = el("textarea");
  actions.id = "authz-actions";
  actions.rows = 3;
  actions.placeholder = "每行一个，例如\nbash\nwrite_file\nmcp_github.create_issue";
  actions.value = ((firstRule && firstRule.actions) || []).join("\n");
  fields.appendChild(field("允许的工具名", "精确匹配；MVP 控制台编辑一条 allow 规则", actions));

  const prefixes = el("textarea");
  prefixes.id = "authz-prefixes";
  prefixes.rows = 3;
  prefixes.placeholder = "每行一个前缀，例如\nmcp_safe_\nbrowser_";
  prefixes.value = ((firstRule && firstRule.action_prefixes) || []).join("\n");
  fields.appendChild(field("允许的工具前缀", "开头匹配；建议以 _ 或 . 结尾", prefixes));

  const skills = el("textarea");
  skills.id = "authz-skills";
  skills.rows = 2;
  skills.placeholder = "每行一个 Skill id";
  skills.value = ((firstRule && firstRule.skills) || []).join("\n");
  fields.appendChild(field("允许的 Skill", "调用时再检批准与租户灰度", skills));
  body.appendChild(fields);

  const errors = el("div", "panel-detail");
  errors.id = "authz-errors";
  errors.style.color = "var(--danger)";
  errors.style.whiteSpace = "pre-wrap";
  errors.hidden = true;
  body.appendChild(errors);

  function syncEnabled() {
    [defaultEffect, actions, prefixes, skills].forEach((node) => {
      node.disabled = !enable.checked || !writable;
    });
  }
  enable.disabled = !writable;
  enable.onchange = syncEnabled;
  syncEnabled();
  if (!writable) {
    body.appendChild(el("div", "hint", "当前角色没有修改鉴权的权限（需要 owner 或 admin），这里只读。"));
  }

  body.appendChild(el("div", "field", "最近的鉴权决策"));
  const history = el("div", "pick-list");
  history.id = "authz-history";
  history.appendChild(el("div", "hint", "加载中…"));
  body.appendChild(history);
  box.appendChild(body);

  api("GET", "/platform/v1/authz/decisions?agent=" + encodeURIComponent(agent.name)).then((rows) => {
    history.innerHTML = "";
    if (!rows || !rows.length) {
      history.appendChild(el("div", "hint", "还没有鉴权决策"));
      return;
    }
    rows.slice(0, 10).forEach((row) => {
      const item = el("div", "pick");
      const text = el("div", "pick-text");
      text.appendChild(el("div", "pick-name",
        row.tool_name + " · " + (AUTHZ_EFFECT_LABEL[row.effect] || row.effect)));
      text.appendChild(el("div", "pick-desc",
        (row.created_at || "").replace("T", " ").slice(0, 19)
        + (row.rule_id ? " · " + row.rule_id : "")
        + (row.subject_id ? " · " + row.subject_id : "")));
      if (row.message && row.effect === "deny") {
        const why = el("div", "pick-desc", row.message);
        why.style.color = "var(--danger)";
        text.appendChild(why);
      }
      item.appendChild(text);
      history.appendChild(item);
    });
  }).catch((e) => {
    history.innerHTML = "";
    history.appendChild(el("div", "hint", "读取鉴权决策失败：" + e.message));
  });

  const foot = el("div", "wizard-foot");
  const cancel = el("button", "btn ghost", "取消");
  cancel.onclick = closeWizard;
  foot.appendChild(cancel);
  foot.appendChild(el("span", "spacer"));
  const save = el("button", "btn primary", "保存");
  save.id = "authz-save";
  save.disabled = !writable;
  save.onclick = async () => {
    let payload;
    if (!enable.checked) {
      payload = { authz: null };
    } else {
      const form = {
        actions: splitNames(actions.value),
        prefixes: splitNames(prefixes.value),
        skills: splitNames(skills.value),
      };
      const checked = validateAuthzForm(form);
      if (checked.problems.length) {
        errors.textContent = checked.problems.join("\n");
        errors.hidden = false;
        return;
      }
      const rule = {
        id: (firstRule && firstRule.id) || "allow-list",
        effect: "allow",
        priority: 100,
        actions: checked.actions,
        action_prefixes: checked.prefixes,
        skills: checked.skills,
      };
      payload = {
        authz: {
          default_effect: defaultEffect.value || "deny",
          rules: [rule],
        },
      };
    }
    errors.hidden = true;
    save.disabled = true;
    try {
      await api("PUT", "/platform/v1/agents/" + encodeURIComponent(agent.name) + "/authz", payload);
      closeWizard();
      toast(enable.checked ? "鉴权已保存，立即生效" : "鉴权已关闭");
      await loadAgents();
      openAgent(agent.name);
    } catch (e) {
      save.disabled = false;
      errors.textContent = "保存失败：" + e.message;
      errors.hidden = false;
    }
  };
  foot.appendChild(save);
  box.appendChild(foot);

  overlay.appendChild(box);
  overlay.classList.remove("hidden");
}

/* ------------------------------ channels ------------------------------ */

async function loadChannels() {
  const [status, bindings, chats] = await Promise.all([
    api("GET", "/platform/v1/channels"),
    api("GET", "/platform/v1/channels/bindings"),
    api("GET", "/platform/v1/channels/chats"),
  ]);
  state.channels = status || [];
  state.channelBindings = bindings || [];
  state.channelChats = chats || [];
  renderChannels();
}

function renderChannels() {
  const list = $("channel-list");
  list.innerHTML = "";
  state.channels.forEach((item) => {
    const panel = el("div", "panel");
    const top = el("div", "panel-top");
    top.appendChild(el("div", "panel-icon", initials(item.label)));
    const names = el("div");
    names.appendChild(el("div", "panel-name", item.label));
    names.appendChild(el("div", "panel-sub", item.detail || ""));
    top.appendChild(names);
    panel.appendChild(top);

    const info = el("div", "panel-detail");
    info.textContent = "回调地址 " + (item.webhook_url || item.webhook_path);
    panel.appendChild(info);

    const foot = el("div", "panel-foot");
    foot.appendChild(el("span", "badge " + (item.enabled && item.configured ? "ok" : "err"),
      item.enabled && item.configured ? "enabled" : "not ready"));
    const spacer = el("span");
    spacer.style.flex = "1";
    foot.appendChild(spacer);
    if (item.app_id) foot.appendChild(el("span", "hint", item.app_id));
    panel.appendChild(foot);
    list.appendChild(panel);
  });

  const count = $("channel-binding-count");
  count.textContent = state.channelBindings.length + " 个绑定";

  const bindings = $("channel-bindings");
  bindings.innerHTML = "";
  if (!state.channelBindings.length) {
    bindings.appendChild(el("div", "hint", "还没有绑定。把机器人拉进群里发一句话，它会出现在下面的「已发现的会话」里，点「绑定」就能接上 Agent。"));
  }
  state.channelBindings.forEach((item) => {
    const panel = el("div", "panel");
    const top = el("div", "panel-top");
    top.appendChild(el("div", "panel-icon", initials(item.agent)));
    const names = el("div");
    names.appendChild(el("div", "panel-name", item.agent));
    names.appendChild(el("div", "panel-sub", item.channel + " · " + item.chat_id
      + (item.external_user_id ? " · 仅 " + item.external_user_id : " · 全员")));
    top.appendChild(names);
    panel.appendChild(top);

    const detail = el("div", "panel-detail");
    detail.textContent = (item.thread_id ? "会话 " + item.thread_id : "还没有跑过对话")
      + (item.last_seen_at ? " · 最近 " + item.last_seen_at : "");
    panel.appendChild(detail);

    const foot = el("div", "panel-foot");
    foot.appendChild(el("span", "badge " + (item.enabled ? "ok" : "err"), item.enabled ? "enabled" : "disabled"));
    const spacer = el("span");
    spacer.style.flex = "1";
    foot.appendChild(spacer);

    const toggle = el("button", "switch" + (item.enabled ? " on" : ""));
    toggle.onclick = async () => {
      try {
        await api("PATCH", "/platform/v1/channels/bindings/" + item.id, { enabled: !item.enabled });
        toast(item.agent + " 已" + (item.enabled ? "停用" : "启用"));
        await loadChannels();
      } catch (e) { toast("切换失败: " + e.message, true); }
    };
    foot.appendChild(toggle);

    const remove = el("button", "btn sm danger", "删除");
    remove.onclick = async () => {
      try {
        await api("DELETE", "/platform/v1/channels/bindings/" + item.id);
        toast("已删除绑定");
        await loadChannels();
      } catch (e) { toast("删除失败: " + e.message, true); }
    };
    foot.appendChild(remove);
    panel.appendChild(foot);
    bindings.appendChild(panel);
  });

  const chats = $("channel-chats");
  chats.innerHTML = "";
  if (!state.channelChats.length) {
    chats.appendChild(el("div", "hint", "机器人还没有收到过消息。"));
  }
  state.channelChats.forEach((chat) => {
    const panel = el("div", "panel");
    const top = el("div", "panel-top");
    top.appendChild(el("div", "panel-icon", initials(chat.chat_id)));
    const names = el("div");
    names.appendChild(el("div", "panel-name", chat.chat_id));
    names.appendChild(el("div", "panel-sub", chat.channel + " · " + (chat.chat_type || "group")
      + " · " + (chat.bound ? "已绑定" : "未绑定")));
    top.appendChild(names);
    panel.appendChild(top);

    if (chat.last_text) panel.appendChild(el("div", "panel-detail", chat.last_text));

    const foot = el("div", "panel-foot");
    const spacer = el("span");
    spacer.style.flex = "1";
    foot.appendChild(spacer);
    const bind = el("button", "btn sm" + (chat.bound ? "" : " primary"), chat.bound ? "再绑定" : "绑定");
    bind.onclick = () => addChannelBindingForm(chat);
    foot.appendChild(bind);
    panel.appendChild(foot);
    chats.appendChild(panel);
  });
}

function addChannelBindingForm(chat) {
  const published = state.agents.filter((a) => a.status === "published").map((a) => a.name);
  const fields = [
    { key: "channel", label: "渠道", options: ["feishu"] },
    { key: "chat_id", label: "会话 ID", placeholder: "oc_...", hint: chat ? chat.chat_id : "机器人收到的会话 id" },
    { key: "external_user_id", label: "限定用户", placeholder: "on_...", hint: "留空表示群里所有人都能触发" },
    { key: "agent", label: "Agent", options: published.length ? published : ["先发布一个 Agent"] },
  ];
  openForm("绑定会话到 Agent", fields, async (v) => {
    const body = {
      channel: v.channel || "feishu",
      chat_id: v.chat_id,
      external_user_id: v.external_user_id || "",
      agent: v.agent,
    };
    const out = await api("POST", "/platform/v1/channels/bindings", body);
    toast("已绑定: " + out.agent);
    await loadChannels();
  });
  if (chat) {
    const node = $("form-chat_id");
    if (node) node.value = chat.chat_id;
  }
}

if ($("add-binding")) {
  $("add-binding").onclick = () => addChannelBindingForm(null);
}

/* ------------------------------ logs ------------------------------ */

async function loadLogs() {
  const params = new URLSearchParams();
  const level = $("log-level").value.trim();
  const keyword = $("log-keyword").value.trim();
  if (level) params.set("level", level);
  if (keyword) params.set("keyword", keyword);
  params.set("since_minutes", $("log-window").value);
  params.set("limit", "100");
  try {
    state.logs = await api("GET", "/platform/v1/logs?" + params.toString());
  } catch (e) {
    state.logs = [];
    toast("日志库不可达: " + e.message, true);
  }
  renderLogs();
}

function renderLogs() {
  const strip = $("log-stats");
  const counts = { error: 0, warn: 0, info: 0 };
  state.logs.forEach((line) => {
    const level = String(line.level || "").toLowerCase();
    if (counts[level] !== undefined) counts[level] += 1;
  });
  const fragment = document.createDocumentFragment();
  [
    [String(state.logs.length), "日志行"],
    [String(counts.error), "错误"],
    [String(counts.warn), "警告"],
  ].forEach(([value, label]) => {
    const box = el("div", "stat");
    box.appendChild(el("div", "stat-value", value));
    box.appendChild(el("div", "stat-label", label));
    fragment.appendChild(box);
  });
  strip.replaceChildren(fragment);

  const list = $("log-list");
  list.innerHTML = "";
  if (!state.logs.length) {
    list.appendChild(el("div", "hint", "没有匹配的日志行。日志库不可达时这里会提示，而调用链那一侧不受影响。"));
    return;
  }
  state.logs.forEach((line) => {
    const card = el("div", "panel");
    const top = el("div", "panel-top");
    top.appendChild(el("div", "panel-icon", initials(line.event || line.logger || "log")));
    const names = el("div");
    names.appendChild(el("div", "panel-name", line.event || line.logger || "log"));
    names.appendChild(el("div", "panel-sub",
      [line.level, line.logger, line.ts].filter(Boolean).join(" · ")));
    top.appendChild(names);
    card.appendChild(top);
    card.appendChild(el("div", "panel-detail", line.message || ""));
    if (line.trace_id) {
      const foot = el("div", "panel-foot");
      foot.appendChild(el("span", "hint", "trace " + String(line.trace_id).slice(0, 12)));
      card.appendChild(foot);
    }
    list.appendChild(card);
  });
}

$("reload-logs").onclick = () => loadLogs();
["log-level", "log-keyword", "log-window"].forEach((id) => {
  const node = $(id);
  if (!node) return;
  node.onchange = () => loadLogs();
});
