/* my-agent-platform console - no build step, plain browser JS. */

const state = {
  agents: [],
  current: null,      // the agent record being edited
  threadId: null,     // conversation thread of the current agent
  models: [],
  usage: null,
};

const $ = (id) => document.getElementById(id);

function headers(extra) {
  const h = {
    "X-Platform-Tenant": $("tenant").value.trim(),
    "X-Platform-User": $("user").value.trim(),
  };
  return Object.assign(h, extra || {});
}

async function api(method, path, body, extraHeaders) {
  const opts = {
    method: method,
    headers: headers(Object.assign({ "Content-Type": "application/json" }, extraHeaders || {})),
  };
  if (body !== undefined) opts.body = JSON.stringify(body);
  const res = await fetch(path, opts);
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch (e) { data = text; }
  if (!res.ok) {
    const detail = data && data.detail ? data.detail : text;
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return data;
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
  const el = $("toast");
  el.textContent = message;
  el.className = "toast show" + (isError ? " err" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = "toast"; }, 4200);
}

function setMessage(text, kind) {
  const el = $("form-msg");
  el.textContent = text || "";
  el.className = "msg" + (kind ? " " + kind : "");
}

/* ---------- readiness ---------- */

async function refreshReadiness() {
  const el = $("ready");
  const label = el.querySelector(".status-text");
  try {
    const res = await fetch("/readyz");
    const data = await res.json();
    if (data.ready) {
      el.className = "status ok";
      label.textContent = "就绪";
      el.title = "DeerFlow: " + data.deerflow_agents_api;
    } else {
      el.className = "status bad";
      label.textContent = "未就绪";
      el.title = "DeerFlow: " + (data.deerflow_agents_api || "unknown");
    }
  } catch (e) {
    el.className = "status bad";
    label.textContent = "不可达";
    el.title = String(e);
  }
}

/* ---------- models ---------- */

async function loadModels() {
  const select = $("f-model");
  try {
    const data = await api("GET", "/platform/v1/catalog/models");
    state.models = data.models || [];
    select.innerHTML = "";
    if (!state.models.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "（DeerFlow 未配置模型）";
      select.appendChild(opt);
      return;
    }
    state.models.forEach((m) => {
      const opt = document.createElement("option");
      opt.value = m.name;
      opt.textContent = m.display_name || m.name;
      select.appendChild(opt);
    });
  } catch (e) {
    toast("加载模型目录失败: " + e.message, true);
  }
}

/* ---------- usage ---------- */

async function loadUsage() {
  try {
    const data = await api("GET", "/platform/v1/usage");
    state.usage = data;
    $("s-tokens").textContent = formatTokens(data.used);
    $("s-tokens").title = data.used + " / " + (data.limit || "无限制") + " tokens（24 小时窗口）";
  } catch (e) {
    $("s-tokens").textContent = "-";
  }
}

/* ---------- agent list ---------- */

function renderList() {
  const list = $("agent-list");
  list.innerHTML = "";

  if (!state.agents.length) {
    const li = document.createElement("li");
    li.className = "empty";
    li.textContent = "这个租户还没有 Agent。点右上角「新建」开始。";
    list.appendChild(li);
    updateStats();
    return;
  }

  state.agents.forEach((agent) => {
    const active = state.current && state.current.name === agent.name;

    const li = document.createElement("li");
    li.className = "agent-item" + (active ? " active" : "");
    li.onclick = () => selectAgent(agent);

    const tile = document.createElement("div");
    tile.className = "tile";
    tile.textContent = initials(agent.name);

    const head = document.createElement("div");
    head.className = "head";
    const name = document.createElement("span");
    name.className = "name";
    name.textContent = agent.display_name || agent.name;
    const badge = document.createElement("span");
    badge.className = "badge " + agent.status;
    badge.textContent = agent.status;
    head.appendChild(name);
    head.appendChild(badge);

    const desc = document.createElement("div");
    desc.className = "desc";
    desc.textContent = agent.description || agent.name;

    li.appendChild(tile);
    li.appendChild(head);
    li.appendChild(desc);
    list.appendChild(li);
  });

  updateStats();
}

function updateStats() {
  $("s-total").textContent = state.agents.length;
  $("s-published").textContent = state.agents.filter((a) => a.status === "published").length;
  const model = state.current && state.current.definition && state.current.definition.model
    ? state.current.definition.model.ref
    : null;
  $("s-model").textContent = model || (state.models[0] ? state.models[0].name : "-");
}

async function loadAgents() {
  try {
    state.agents = await api("GET", "/platform/v1/agents");
    renderList();
  } catch (e) {
    toast("加载 Agent 列表失败: " + e.message, true);
  }
}

/* ---------- editor ---------- */

function resetEditor() {
  state.current = null;
  state.threadId = null;
  $("editor-title").textContent = "新建 Agent";
  $("editor-sub").textContent = "定义提示词、能力与模型";
  $("editor-status").textContent = "draft";
  $("editor-status").className = "badge draft";
  $("editor-avatar").textContent = "+";
  $("f-name").value = "";
  $("f-name").disabled = false;
  $("f-desc").value = "";
  $("f-prompt").value = "";
  $("f-thinking").value = "false";
  $("publish").disabled = true;
  $("archive").disabled = true;
  $("chat").classList.add("hidden");
  setMessage("");
  renderList();
}

function selectAgent(agent) {
  state.current = agent;
  state.threadId = null;
  const def = agent.definition || {};

  $("editor-title").textContent = agent.display_name || agent.name;
  $("editor-sub").textContent = agent.description || agent.name;
  $("editor-status").textContent = agent.status;
  $("editor-status").className = "badge " + agent.status;
  $("editor-avatar").textContent = initials(agent.name);

  $("f-name").value = agent.name;
  $("f-name").disabled = true;
  $("f-desc").value = agent.description || "";
  $("f-prompt").value = def.system_prompt || "";
  if (def.model && def.model.ref) $("f-model").value = def.model.ref;
  $("f-thinking").value = def.model && def.model.thinking_enabled ? "true" : "false";

  $("publish").disabled = agent.status === "archived";
  $("archive").disabled = agent.status !== "published";

  $("chat").classList.remove("hidden");
  $("chat-title").textContent = agent.display_name || agent.name;
  $("chat-avatar").textContent = initials(agent.name);
  $("chat-status").textContent = agent.status;
  $("chat-status").className = "badge " + agent.status;
  $("chat-meta").textContent = agent.status === "published"
    ? "已发布到 DeerFlow，可以开始对话"
    : "尚未发布，对话不可用";
  $("messages").innerHTML = "";

  setMessage("");
  renderList();
}

function definitionFromForm() {
  const model = { ref: $("f-model").value || null };
  model.thinking_enabled = $("f-thinking").value === "true";
  return {
    schema_version: "1.0",
    name: $("f-name").value.trim(),
    display_name: $("f-name").value.trim(),
    description: $("f-desc").value.trim(),
    system_prompt: $("f-prompt").value,
    model: model,
    visibility: "private",
  };
}

/* ---------- actions ---------- */

async function saveDraft() {
  const definition = definitionFromForm();
  if (!definition.name) { setMessage("请填写 Agent 名称", "err"); return; }
  if (!definition.system_prompt.trim()) { setMessage("请填写系统提示词", "err"); return; }
  setMessage("保存中…");
  try {
    const agent = await api("POST", "/platform/v1/agents", definition);
    setMessage("已保存草稿", "ok");
    state.current = agent;
    $("f-name").disabled = true;
    await loadAgents();
    selectAgent(agent);
    toast("草稿已创建: " + agent.name);
  } catch (e) {
    setMessage(e.message, "err");
    toast("保存失败: " + e.message, true);
  }
}

async function publishAgent() {
  if (!state.current) return;
  setMessage("发布中…");
  try {
    const agent = await api("POST", "/platform/v1/agents/" + state.current.name + "/publish");
    setMessage("已发布到 DeerFlow", "ok");
    await loadAgents();
    selectAgent(agent);
    toast("已发布: " + agent.name);
  } catch (e) {
    setMessage(e.message, "err");
    toast("发布失败: " + e.message, true);
  }
}

async function archiveAgent() {
  if (!state.current) return;
  try {
    await api("DELETE", "/platform/v1/agents/" + state.current.name);
    toast("已归档: " + state.current.name);
    await loadAgents();
    resetEditor();
  } catch (e) {
    toast("归档失败: " + e.message, true);
  }
}

/* ---------- chat ---------- */

function appendMessage(who, text, kind) {
  const box = $("messages");
  const div = document.createElement("div");
  div.className = "bubble " + (kind || "assistant");
  if (who) {
    const label = document.createElement("div");
    label.className = "who";
    label.textContent = who;
    div.appendChild(label);
  }
  div.appendChild(document.createTextNode(text));
  box.appendChild(div);
  box.scrollTop = box.scrollHeight;
  return div;
}

async function send() {
  const input = $("chat-input");
  const text = input.value.trim();
  if (!text) return;
  if (!state.current || state.current.status !== "published") {
    toast("请先发布这个 Agent", true);
    return;
  }
  input.value = "";
  appendMessage("你", text, "user");
  const pending = appendMessage("系统", "思考中…", "system");

  try {
    const body = { message: text };
    if (state.threadId) body.thread_id = state.threadId;
    const out = await api("POST", "/platform/v1/agents/" + state.current.name + "/chat", body);
    state.threadId = out.thread_id;
    pending.remove();
    appendMessage(state.current.display_name || state.current.name, out.reply || "(空回复)", "assistant");
    $("chat-meta").textContent = "thread " + out.thread_id;
    loadUsage();
  } catch (e) {
    pending.remove();
    appendMessage("系统", "调用失败: " + e.message, "system");
    toast("对话失败: " + e.message, true);
  }
}

/* ---------- wiring ---------- */

$("new-agent").onclick = resetEditor;
$("save-draft").onclick = saveDraft;
$("publish").onclick = publishAgent;
$("archive").onclick = archiveAgent;
$("send").onclick = send;

$("chat-input").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && !ev.shiftKey) {
    ev.preventDefault();
    send();
  }
});

["tenant", "user"].forEach((id) => {
  $(id).addEventListener("change", () => {
    resetEditor();
    loadAgents();
    loadUsage();
  });
});

(async function boot() {
  await refreshReadiness();
  await loadModels();
  await loadAgents();
  await loadUsage();
  resetEditor();
  setInterval(refreshReadiness, 15000);
})();

/* ---------- catalog view ---------- */

function switchView(view) {
  const isCatalog = view === "catalog";
  $("view-agents").classList.toggle("active", !isCatalog);
  $("view-catalog").classList.toggle("active", isCatalog);
  $("catalog").classList.toggle("hidden", !isCatalog);
  $("chat").classList.add("hidden");
  $("editor").classList.toggle("hidden", isCatalog);
  $("agent-list").classList.toggle("hidden", isCatalog);
  if (isCatalog) {
    loadCatalog();
  } else {
    if (state.current) selectAgent(state.current);
  }
}

function catalogMessage(text, kind) {
  const el = $("catalog-msg");
  el.textContent = text || "";
  el.className = "msg" + (kind ? " " + kind : "");
}

function catItem(name, detail, badge) {
  const li = document.createElement("li");
  li.className = "cat-item";
  const main = document.createElement("div");
  main.className = "cat-main";
  const title = document.createElement("div");
  title.className = "cat-name";
  title.textContent = name;
  const sub = document.createElement("div");
  sub.className = "cat-detail";
  sub.textContent = detail || "";
  main.appendChild(title);
  main.appendChild(sub);
  li.appendChild(main);
  if (badge) {
    li.appendChild(badge);
  }
  return li;
}

function statusBadge(text, kind) {
  const b = document.createElement("span");
  b.className = "badge " + kind;
  b.textContent = text;
  return b;
}

async function loadCatalog() {
  catalogMessage("加载中…");
  try {
    const [models, mcp, skills] = await Promise.all([
      api("GET", "/platform/v1/catalog/models"),
      api("GET", "/platform/v1/catalog/mcp"),
      api("GET", "/platform/v1/catalog/skills"),
    ]);
    renderModels(models);
    renderMcp(mcp);
    renderSkills(skills);
    catalogMessage("");
  } catch (e) {
    catalogMessage(e.message, "err");
  }
}

function renderModels(data) {
  const list = $("cat-models");
  list.innerHTML = "";
  const rows = data.platform || [];
  $("cat-model-count").textContent = rows.length;
  if (!rows.length) {
    const li = document.createElement("li");
    li.className = "empty";
    li.textContent = "目录为空。用下面的表单加入一个模型。";
    list.appendChild(li);
    return;
  }
  rows.forEach((m) => {
    const li = catItem(
      m.name,
      m.provider + " · " + m.model + (m.secret_ref ? " · key: " + m.secret_ref : ""),
      statusBadge(m.enabled ? "enabled" : "disabled", m.enabled ? "published" : "archived")
    );
    const del = document.createElement("button");
    del.className = "cat-del";
    del.textContent = "删除";
    del.onclick = async () => {
      try {
        await api("DELETE", "/platform/v1/catalog/models/" + encodeURIComponent(m.name));
        toast("已删除: " + m.name);
        loadCatalog();
      } catch (e) {
        toast("删除失败: " + e.message, true);
      }
    };
    li.appendChild(del);
    list.appendChild(li);
  });
}

function renderMcp(data) {
  const list = $("cat-mcp");
  list.innerHTML = "";
  const rows = data.platform || [];
  $("cat-mcp-count").textContent = rows.length;
  if (!rows.length) {
    const li = document.createElement("li");
    li.className = "empty";
    li.textContent = "目录为空。加入一个 MCP server 后即可被 Agent 勾选。";
    list.appendChild(li);
    return;
  }
  rows.forEach((m) => {
    const detail = m.transport + " · " + (m.command || m.url || "");
    const li = catItem(m.installation_id, detail, statusBadge(m.enabled ? "enabled" : "disabled", m.enabled ? "published" : "archived"));
    const del = document.createElement("button");
    del.className = "cat-del";
    del.textContent = "删除";
    del.onclick = async () => {
      try {
        await api("DELETE", "/platform/v1/catalog/mcp/" + encodeURIComponent(m.installation_id));
        toast("已删除: " + m.installation_id);
        loadCatalog();
      } catch (e) {
        toast("删除失败: " + e.message, true);
      }
    };
    li.appendChild(del);
    list.appendChild(li);
  });
}

function renderSkills(data) {
  const list = $("cat-skills");
  list.innerHTML = "";
  const rows = data.skills || [];
  $("cat-skill-count").textContent = rows.length;
  if (!rows.length) {
    const li = document.createElement("li");
    li.className = "empty";
    li.textContent = "部署里没有发现 skill。把 skill 目录挂到 /app/skills/public。";
    list.appendChild(li);
    return;
  }
  rows.forEach((s) => {
    const li = catItem(s.name, s.description || "", statusBadge(s.enabled ? "enabled" : "disabled", s.enabled ? "published" : "archived"));
    const toggle = document.createElement("button");
    toggle.className = "switch" + (s.enabled ? " on" : "");
    toggle.setAttribute("aria-label", "切换 " + s.name);
    toggle.onclick = async () => {
      try {
        await api("PUT", "/platform/v1/catalog/skills/" + encodeURIComponent(s.name), { enabled: !s.enabled });
        toast(s.name + " 已" + (s.enabled ? "停用" : "启用"));
        loadCatalog();
      } catch (e) {
        toast("切换失败: " + e.message, true);
      }
    };
    li.appendChild(toggle);
    list.appendChild(li);
  });
}

$("view-agents").onclick = () => switchView("agents");
$("view-catalog").onclick = () => switchView("catalog");

$("form-model").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const body = {
    name: $("m-name").value.trim(),
    provider: $("m-provider").value,
    model: $("m-model").value.trim(),
    secret_ref: $("m-secret").value.trim() || null,
    enabled: true,
    capabilities: {},
  };
  if (!body.name || !body.model) {
    catalogMessage("请填写名称和模型名", "err");
    return;
  }
  catalogMessage("下发中…");
  try {
    const out = await api("POST", "/platform/v1/catalog/models", body);
    await loadCatalog();
    await loadModels();
    catalogMessage("已下发: " + (out.pushed || []).join(", "), "ok");
    toast("模型已加入目录并下发");
  } catch (e) {
    catalogMessage(e.message, "err");
    toast("下发失败: " + e.message, true);
  }
});

$("form-mcp").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const transport = $("p-transport").value;
  const argsRaw = $("p-args").value.trim();
  const body = {
    installation_id: $("p-id").value.trim(),
    transport: transport,
    command: transport === "stdio" ? $("p-command").value.trim() || null : null,
    args: argsRaw ? argsRaw.split(/\s+/) : [],
    url: transport === "stdio" ? null : $("p-url").value.trim() || null,
    enabled: true,
  };
  if (!body.installation_id) {
    catalogMessage("请填写安装 ID", "err");
    return;
  }
  catalogMessage("下发中…");
  try {
    const out = await api("POST", "/platform/v1/catalog/mcp", body);
    await loadCatalog();
    catalogMessage("已下发: " + (out.pushed || []).join(", "), "ok");
    toast("MCP server 已加入目录并下发");
  } catch (e) {
    catalogMessage(e.message, "err");
    toast("下发失败: " + e.message, true);
  }
});

$("catalog-sync").onclick = async () => {
  catalogMessage("同步中…");
  try {
    const out = await api("POST", "/platform/v1/catalog/sync");
    const models = (out.models && out.models.pushed) || [];
    const mcp = (out.mcp && out.mcp.pushed) || [];
    const skills = (out.skills && out.skills.pushed) || [];
    await loadCatalog();
    await loadModels();
    catalogMessage(
      "已同步 — 模型 " + models.length + " 个，MCP " + mcp.length + " 个，Skill " + skills.length + " 个",
      "ok"
    );
    toast("目录已同步到 DeerFlow");
  } catch (e) {
    catalogMessage(e.message, "err");
    toast("同步失败: " + e.message, true);
  }
};
