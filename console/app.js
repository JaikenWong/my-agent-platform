/* my-agent-platform console - no build step, plain ES modules free JS. */

const state = {
  agents: [],
  current: null,      // the agent record being edited
  threadId: null,     // conversation thread of the current agent
  models: [],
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
  try {
    const res = await fetch("/readyz");
    const data = await res.json();
    if (data.ready) {
      el.className = "status ok";
      el.textContent = "就绪";
      el.title = "DeerFlow: " + data.deerflow_agents_api;
    } else {
      el.className = "status bad";
      el.textContent = "未就绪";
      el.title = "DeerFlow: " + (data.deerflow_agents_api || "unknown");
    }
  } catch (e) {
    el.className = "status bad";
    el.textContent = "控制面不可达";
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

/* ---------- agent list ---------- */

function renderList() {
  const list = $("agent-list");
  list.innerHTML = "";
  if (!state.agents.length) {
    const li = document.createElement("li");
    li.className = "empty";
    li.textContent = "还没有 Agent，点右上角「新建」。";
    list.appendChild(li);
    return;
  }
  state.agents.forEach((agent) => {
    const li = document.createElement("li");
    li.className = "agent-item" + (state.current && state.current.name === agent.name ? " active" : "");
    li.onclick = () => selectAgent(agent);

    const row = document.createElement("div");
    row.className = "row";
    const name = document.createElement("span");
    name.className = "name";
    name.textContent = agent.display_name || agent.name;
    const badge = document.createElement("span");
    badge.className = "badge " + agent.status;
    badge.textContent = agent.status;
    row.appendChild(name);
    row.appendChild(badge);

    const desc = document.createElement("div");
    desc.className = "desc";
    desc.textContent = agent.description || agent.name;

    li.appendChild(row);
    li.appendChild(desc);
    list.appendChild(li);
  });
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
  $("editor-status").textContent = "draft";
  $("editor-status").className = "badge draft";
  $("f-name").value = "";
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
  $("editor-status").textContent = agent.status;
  $("editor-status").className = "badge " + agent.status;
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
  appendMessage("系统", "思考中…", "system");
  const pending = $("messages").lastElementChild;

  try {
    const body = { message: text };
    if (state.threadId) body.thread_id = state.threadId;
    const out = await api("POST", "/platform/v1/agents/" + state.current.name + "/chat", body);
    state.threadId = out.thread_id;
    pending.remove();
    appendMessage(state.current.display_name || state.current.name, out.reply || "(空回复)", "assistant");
    $("chat-meta").textContent = "thread " + out.thread_id;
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
  });
});

(async function boot() {
  await refreshReadiness();
  await loadModels();
  await loadAgents();
  resetEditor();
  setInterval(refreshReadiness, 15000);
})();
