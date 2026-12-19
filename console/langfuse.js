/* Only platform run IDs are used to fetch details. No Langfuse credentials in the browser. */
let observationRequest = 0;

function canReadLangfuse() {
  return ["owner", "admin"].includes(state.identity?.role) || (state.identity?.provider === "dev" && !state.identity.role);
}

function langfuseAgentTitle(tag, name) {
  const title = el(tag, "", observationAgentName(name));
  if (name && title.textContent !== name) title.title = name;
  return title;
}

function showObservations(active, traceId = "") {
  const request = ++observationRequest;
  const hash = active ? "#traces/langfuse" : "#traces/platform";
  if (location.hash !== hash) history.replaceState(null, "", hash);
  $("platform-tab").onclick = () => showObservations(false);
  $("langfuse-tab").onclick = () => showObservations(true);
  $("platform-tab").setAttribute("aria-pressed", !active);
  $("langfuse-tab").setAttribute("aria-pressed", active);
  $("platform-traces").hidden = active;
  $("lf-view").hidden = !active;
  $("page-sub").textContent = active ? "查看模型调用、工具执行与 Token 用量" : "排查接口错误和慢请求，查看 Agent 运行过程";
  if (!active) return loadTraces();
  $("lf-scope").textContent = traceId ? "平台 Trace · " + traceId :
    "最近 30 次 DeerFlow 运行，最多查看 8 个会话。仅展示已匹配的观测。";
  $("lf-clear").hidden = !traceId;
  $("lf-clear").onclick = () => showObservations(true);
  $("lf-refresh").onclick = () => showObservations(true, traceId);
  const content = $("lf-content");
  if (!canReadLangfuse()) {
    content.replaceChildren(el("div", "panel", "Langfuse 调用详情仅向租户所有者和管理员开放。"));
    return;
  }
  content.replaceChildren(el("div", "panel", "正在匹配 Langfuse 追踪…"));
  const query = traceId ? "?trace_id=" + encodeURIComponent(traceId) : "";
  return Promise.all([api("GET", "/platform/v1/langfuse" + query), state.agentsReady]).then(([{runs}]) => {
    if (request !== observationRequest) return;
    if (!runs.length) {
      content.replaceChildren(el("div", "panel", "还没有匹配的 Langfuse 追踪。请确认 DeerFlow 已开启追踪，数据写入后刷新。"));
      return;
    }
    const layout = el("div", "lf-layout");
    const list = el("div", "lf-runs");
    const detail = el("div", "lf-detail");
    layout.append(list, detail);
    content.replaceChildren(layout);
    let selected;
    for (const run of runs) {
      const button = el("button", "lf-run");
      const stamp = new Date(run.started_at).toLocaleString("zh-CN", {hour12:false});
      button.append(langfuseAgentTitle("b", run.agent), el("time", "", stamp),
        el("span", "hint", run.trace_id.slice(0,12) + " · " + run.roots + " 条追踪"));
      button.onclick = async () => {
        selected = run.id;
        for (const item of list.children) item.setAttribute("aria-pressed", item === button);
        detail.replaceChildren(el("div", "panel", "正在读取调用树…"));
        try {
          const data = await api("GET", "/platform/v1/langfuse/" + run.id);
          if (selected === run.id) renderLangfuse(detail, run, data);
        } catch (error) {
          if (selected === run.id) detail.replaceChildren(el("div", "panel", error.message));
        }
      };
      list.append(button);
    }
    list.firstElementChild.click();
  }).catch(error => {
    if (request === observationRequest) content.replaceChildren(el("div", "panel", error.message));
  });
}

function renderLangfuse(detail, run, data) {
  const spans = data.trees.flatMap(tree => tree.spans);
  const generations = spans.filter(s => s.kind === "GENERATION");
  const tokens = generations.reduce((sum, s) => sum + s.tokens, 0);
  const duration = ms => ms == null ? "—" : ms < 1000 ? ms + " ms" : (ms / 1000).toFixed(2) + " s";
  const head = el("div", "panel");
  head.append(langfuseAgentTitle("h2", run.agent), el("div", "hint", "平台 Trace · " + run.trace_id));
  const metrics = el("div", "lf-metrics");
  for (const [label, value] of [["运行耗时", duration(run.duration_ms)], ["模型调用", generations.length],
    ["工具调用", spans.filter(s => s.kind === "TOOL").length], ["Token", tokens.toLocaleString()]]) {
    const cell = el("div");
    cell.append(el("span", "hint", label), el("b", "", value));
    metrics.append(cell);
  }
  head.append(metrics);
  if (data.partial) head.append(el("span", "hint", "仅统计已加载的节点，每次最多 6 条追踪，每条最多 100 个节点。"));
  detail.replaceChildren(head);
  for (const tree of data.trees) {
    const panel = el("div", "panel lf-tree");
    panel.append(el("div", "hint", "Langfuse · " + tree.trace_id));
    const filters = el("div", "tabs");
    const rows = el("div");
    const show = compact => {
      rows.replaceChildren();
      for (const node of filters.children) node.setAttribute("aria-pressed", node === filters.children[+compact]);
      for (const s of tree.spans) {
        const model = s.kind === "GENERATION";
        if (compact && !model && s.kind !== "TOOL" && !s.error) continue;
        const row = el("div", "lf-node");
        row.style.setProperty("--depth", compact ? 0 : Math.min(6, s.depth));
        const text = el("div");
        text.append(el("b", "", s.model || s.name));
        if (model) text.append(el("div","hint", "输入 " + s.input + " · 输出 " + s.output + " · 共 " + s.tokens + " Token"));
        row.append(el("span", "badge " + (s.error ? "err" : model ? "published" : s.kind === "TOOL" ? "ok" : ""),
          (s.error ? "失败 · " : "") + s.kind), text, el("span", "hint", duration(s.duration_ms)));
        rows.append(row);
      }
      if (!rows.children.length) rows.append(el("span","hint","此追踪没有模型或工具调用。"));
    };
    for (const label of ["完整调用树", "模型与工具"]) {
      const filter = el("button", "", label);
      filter.onclick = () => show(filter === filters.lastElementChild);
      filters.append(filter);
    }
    show(true);
    panel.append(filters, rows);
    detail.append(panel);
  }
}
