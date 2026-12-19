// A trace is one operation. Filter after grouping so a matched run retains its API and events.
const traceTable = { items: [], page: 0, grouped: false, sort: "time", request: 0 };
const tracePageSize = 20;

function traceOperation(method, path) {
  const route = path.replace(/^\/platform\/v1\/?/, "");
  const names = {
    "GET usage":"查询用量", "GET usage/reservations":"预算预留", "GET agents":"查询 Agent",
    "POST agents":"创建 Agent", "GET auth/me":"登录状态", "GET runtime/models":"可用模型",
    "GET runtime/targets":"执行框架", "GET runtime/tool-groups":"工具组", "GET traces":"查询调用链",
    "GET langfuse":"模型追踪", "GET logs":"查询日志", "GET metrics":"读取指标",
    "GET catalog/mcp":"MCP 目录", "GET catalog/skills":"Skill 目录", "GET catalog/models":"模型目录",
    "GET catalog/knowledge-bases":"知识库目录", "GET channels":"渠道列表", "GET alerts":"查询告警",
    "GET alerts/dashboard":"告警看板", "GET lab/jobs":"评测历史", "POST lab/jobs":"提交评测",
  };
  if (names[method + " " + route]) return names[method + " " + route];
  const [area, name, action, id, nested] = route.split("/");
  if (area === "agents" && name) {
    if (!action) return ({GET:"Agent 详情",PUT:"更新 Agent",DELETE:"归档 Agent"})[method];
    if (action === "runs") return nested === "events" ? "运行事件" : id ? "运行状态" : method === "POST" ? "发起运行" : "运行历史";
    return ({chat:"Agent 对话",publish:"发布 Agent",confirmation:"二次确认",authz:"运行鉴权",versions:"版本历史"})[action];
  }
  return ({quota:"配额检查",confirmations:"工具确认",channels:"渠道管理",auth:"身份认证",
    langfuse:"模型调用详情",traces:"调用详情",catalog:"资源目录",audit:"操作审计"})[area];
}

// Both observability views use the current tenant's Studio names.
function observationAgentName(name) {
  if (!name) return "DeerFlow";
  const agent = state.agents.find(a => a.name === name);
  return agent?.definition?.display_name?.trim() || name;
}

function describeTrace(trace) {
  const apiSpan = trace.spans.find(s => s.kind === "api");
  const run = trace.spans.find(s => s.kind === "run");
  const first = run || apiSpan || trace.spans[0] || {};
  const detail = apiSpan?.detail || {};
  const method = detail.method || apiSpan?.title?.split(" ")[0];
  const path = detail.path || apiSpan?.title?.split(" ")[1] || "";
  const verb = run ? "RUN" : method || (first.kind || "event").toUpperCase();
  const runtime = run?.detail?.harness;
  const target = run ? observationAgentName(trace.agent_name) : path || first.title || "运行事件";
  const label = runtime ? harnessNames[runtime] : run ? "Agent 运行" : apiSpan ? traceOperation(method, path) || "接口请求" : "平台事件";
  const status = String(first.status || "unknown").toLowerCase();
  const code = detail.status_code;
  const failed = trace.error_count > 0 || code >= 400 || ["failed","error","cancelled","interrupted"].includes(status);
  const outcome = failed ? "error" : ["ok","success","succeeded","completed"].includes(status) ? "ok" : "unknown";
  const http = {400:"请求错误",401:"未认证",403:"无权限",404:"未找到",409:"冲突",422:"参数错误",
    429:"请求受限",500:"服务异常",502:"网关异常",503:"不可用",504:"超时"};
  const result = outcome === "error" ? http[code] || "失败" : outcome === "ok" ? "成功" : "未知";
  return {trace, verb, label, target, runtime, outcome, result, code: run ? null : code,
    time: Date.parse(trace.started_at) || 0, duration: trace.duration_ms,
    key: JSON.stringify([verb, run ? trace.agent_name : target]),
    search: [verb, label, target, runtime, run?.detail?.sandbox, run?.detail?.model, path, result, code, trace.trace_id, trace.agent_name].join(" ").toLowerCase()};
}

function traceP95(values) {
  const sorted = values.filter(Number.isFinite).sort((a,b) => a-b);
  if (!sorted.length) return null;
  const i = (sorted.length - 1) * .95;
  const low = Math.floor(i);
  return Math.round(sorted[low] + (sorted[Math.ceil(i)] - sorted[low]) * (i - low));
}

function groupedTraces(items) {
  const groups = new Map();
  for (const item of items) {
    if (!groups.has(item.key)) groups.set(item.key, {...item, count:0, failures:0, timings:[]});
    const group = groups.get(item.key);
    group.time = Math.max(item.time,group.time);
    group.count++;
    if (item.outcome === "error") group.failures++;
    group.timings.push(item.duration);
  }
  return [...groups.values()].map(group => ({...group,duration:traceP95(group.timings)}));
}

function traceDuration(ms) {
  return !Number.isFinite(ms) ? "—" : ms >= 1000 ? (ms/1000).toFixed(2) + " s" : ms + " ms";
}

function traceTime(value) {
  if (!value) return el("span","","—");
  const d = new Date(value);
  const pad = n => String(n).padStart(2,"0");
  const stamp = el("time","trace-time",pad(d.getMonth()+1)+"-"+pad(d.getDate())+"  "+[d.getHours(),d.getMinutes(),d.getSeconds()].map(pad).join(":"));
  stamp.dateTime = d.toISOString();
  stamp.title = d.toLocaleString("zh-CN");
  return stamp;
}

function traceDetails(item) {
  const { trace } = item;
  const box = el("div","trace-detail");
  const ids = el("div","trace-ids");
  ids.append(el("span","","Trace ID"),el("code","",trace.trace_id));
  const copy = el("button","link-btn","复制");
  copy.onclick = async () => {
    try { await navigator.clipboard.writeText(trace.trace_id); toast("已复制 Trace ID"); }
    catch { toast("无法访问剪贴板，请选中 ID 复制",true); }
  };
  ids.append(copy);
  box.append(el("strong","",item.verb + " " + item.target),ids);
  const run = trace.spans.find(s => s.kind === "run");
  if (run) {
    const usage = run.detail || {};
    const info = el("div","trace-ids");
    info.append(el("span","","模型调用 " + (usage.llm_call_count ?? "—") + " 次"),
      el("span","","输入 " + (usage.total_input_tokens ?? "—") + " · 输出 " + (usage.total_output_tokens ?? "—") + " Token"));
    if (item.runtime) {
      info.prepend(el("strong","",item.label + " · " + usage.model + " · " + runtimeSandboxes[usage.sandbox]));
      info.append(el("span","","工具调用 " + (usage.tool_call_count ?? "—") + " 次"),
        el("span","",usage.billing === "local" ? "本机推理 · API 费用 0" : "API 费用未知"));
    }
    if (run.thread_id) info.append(el("code","","会话 " + run.thread_id));
    box.append(info);
  }
  if (trace.spans.length > 1) {
    const waterfall = el("div","trace-waterfall");
    const max = Math.max(1,...trace.spans.map(s=>s.duration_ms || 0));
    for (const span of trace.spans) {
      const row = el("div","trace-step");
      let name = span.kind === "run" ? item.target : span.title || span.kind;
      if (span.kind === "model" && span.detail?.input != null) {
        name += " · 输入 " + span.detail.input + " / 输出 " + span.detail.output;
      }
      if (span.status === "error") name += " · 失败";
      const track = el("div","wf-track");
      if (Number.isFinite(span.duration_ms)) {
        const bar = el("div","wf-bar" + (["error","failed"].includes(span.status) ? " err" : span.kind === "run" ? " run" : ""));
        bar.style.width = Math.max(1,span.duration_ms/max*100) + "%";
        track.append(bar);
      }
      row.append(el("span","trace-kind",span.kind),el("span","",name),track,el("span","wf-dur",traceDuration(span.duration_ms)));
      waterfall.append(row);
      if (span.kind === "event" && span.detail && Object.keys(span.detail).length) {
        const detail = el("details","trace-event");
        detail.append(el("summary","","事件详情"),el("pre","",JSON.stringify(span.detail,null,2)));
        waterfall.append(detail);
      }
    }
    box.append(waterfall);
  }
  return box;
}

function traceMode(grouped, key = null) {
  traceTable.grouped = grouped;
  traceTable.key = key;
  traceTable.sort = grouped ? "count" : "time";
  traceTable.ascending = false;
  $("trace-rows").setAttribute("aria-pressed",!grouped);
  $("trace-groups").setAttribute("aria-pressed",grouped);
  renderTraceTable();
}

function traceRow(item, grouped) {
  const tr = el("tr","trace-line");
  const add = (value, className) => {
    const td = el("td",className);
    td.append(value);
    tr.append(td);
  };
  const action = el("button","trace-action");
  const method = ["GET","POST","DELETE","RUN","PUT","PATCH"].includes(item.verb) ? item.verb : "other";
  const name = el("span","trace-name");
  name.append(el("b","",item.label),el("code","",item.target));
  action.append(el("span","trace-verb verb-"+method,item.verb),name);
  if (!grouped && item.trace.tokens?.total) {
    action.append(el("span","trace-tokens",formatTokens(item.trace.tokens.total)+" Token"));
  }
  action.title = item.verb + " " + item.target;
  if (item.verb === "RUN" && item.trace.agent_name && item.trace.agent_name !== item.target) {
    action.title += " (" + item.trace.agent_name + ")";
  }
  add(action,"trace-operation");
  if (grouped) {
    add(String(item.count),"trace-count");
    add(el("span",item.failures ? "trace-bad" : "",item.failures),"trace-failures");
  } else {
    add(el("span","trace-result "+item.outcome,(item.code ? item.code+" " : "")+item.result),"trace-status");
    add(String(item.trace.span_count),"trace-count");
  }
  add(traceDuration(item.duration),"trace-duration");
  add(traceTime(item.time),"trace-at");
  const links = el("div","trace-links");
  if (!grouped && item.trace.kinds.run && !item.runtime && canReadLangfuse()) {
    const lf = el("button","link-btn","Langfuse");
    lf.onclick = () => showObservations(true,item.trace.trace_id);
    links.append(lf);
  }
  const toggle = el("button","trace-toggle");
  toggle.append(icon("arrow"));
  links.append(toggle);
  add(links,"trace-last");
  function expanded(on) {
    action.setAttribute("aria-expanded",on);
    toggle.setAttribute("aria-expanded",on);
    toggle.setAttribute("aria-label",(on ? "收起" : "展开") + item.label);
  }
  if (grouped) toggle.setAttribute("aria-label","查看明细");
  else expanded(false);
  tr.onclick = event => {
    if (event.target.closest(".link-btn")) return;
    if (grouped) return traceMode(false,item.key);
    if (action.getAttribute("aria-expanded")==="true") {
      tr.nextElementSibling.remove();
      expanded(false);
    } else {
      const row = el("tr","trace-extra");
      const cell = row.insertCell();
      cell.colSpan = tr.cells.length;
      cell.append(traceDetails(item));
      tr.after(row);
      expanded(true);
    }
  };
  return tr;
}

function renderTraceTable(page = 0) {
  const { grouped, sort, key, items } = traceTable;
  traceTable.page = page;
  const kind = $("trace-kind").value;
  const outcome = $("trace-status").value;
  const query = $("trace-search").value.trim().toLowerCase();
  const filtered = items.filter(item => (!key || item.key===key) && (!kind || item.trace.kinds[kind]) &&
    (!outcome || item.outcome===outcome) && item.search.includes(query));
  const rows = grouped ? groupedTraces(filtered) : filtered;
  rows.sort((a,b) => ((b[sort] ?? -1)-(a[sort] ?? -1))*(traceTable.ascending ? -1 : 1) || b.time-a.time);
  const stats = $("trace-stats");
  const failures = filtered.filter(item=>item.outcome==="error").length;
  stats.replaceChildren();
  if (key) {
    const [verb, path] = JSON.parse(key);
    const clear = el("button","link-btn","清除操作筛选 ×");
    clear.title = verb+" "+path;
    clear.onclick = () => traceMode(false);
    stats.append(clear);
  }
  const capped = traceTable.total > items.length;
  if (capped && filtered.length < items.length) stats.append(el("span","hint","最近 "+items.length+" 条内"));
  const runs = filtered.filter(item=>item.trace.kinds.run);
  const prefix = capped && filtered.length === items.length ? "最近 " : "";
  stats.append(el("span","",prefix+filtered.length+" 条调用"));
  if (runs.length && runs.length !== filtered.length) stats.append(el("span","",runs.length+" 次运行"));
  stats.append(el("span",failures?"trace-bad":"",failures+" 条失败"),
    el("span","","P95 "+traceDuration(traceP95(filtered.map(item=>item.duration)))));
  const list = $("trace-list");
  const pager = $("trace-pager");
  pager.replaceChildren();
  list.replaceChildren();
  if (!rows.length) {
    list.append(el("div","trace-empty",items.length ? "没有符合筛选条件的调用" : "当前时间范围内没有记录"));
    return;
  }
  const table = el("table",grouped ? "trace-table grouped" : "trace-table");
  const head = table.createTHead().insertRow();
  const columns = grouped ? [["操作"],["调用次数","count"],["失败次数","failures"],["P95 耗时","duration"],["最近调用","time"],["明细"]]
    : [["操作"],["状态"],["节点"],["耗时","duration"],["时间","time"],["详情"]];
  for (const [label,field] of columns) {
    const th = el("th");
    th.scope = "col";
    if (field) {
      const active = field === sort;
      const arrow = active ? traceTable.ascending ? " ↑" : " ↓" : " ↕";
      const sortButton = el("button",active ? "trace-sorted" : "",label+arrow);
      sortButton.onclick = () => {
        traceTable.ascending = active && !traceTable.ascending;
        traceTable.sort = field;
        renderTraceTable();
      };
      if (active) th.setAttribute("aria-sort",traceTable.ascending ? "ascending" : "descending");
      th.append(sortButton);
    } else th.textContent = label;
    head.append(th);
  }
  const body = table.createTBody();
  const start = page * tracePageSize;
  for (const item of rows.slice(start,start+tracePageSize)) body.append(traceRow(item,grouped));
  list.append(table);
  pager.append(el("span","hint","共 "+rows.length+(grouped?" 项操作":" 条记录")),el("span","spacer"));
  const pages = Math.ceil(rows.length / tracePageSize);
  const button = (label, next) => {
    const b = el("button","btn sm",label);
    b.disabled = next<0 || next>=pages;
    b.onclick = () => { renderTraceTable(next); $("platform-traces").scrollIntoView({block:"start"}); };
    return b;
  };
  pager.append(button("上一页",page-1),el("span","",String(page+1)+" / "+pages),button("下一页",page+1));
}

async function loadTraces() {
  const request = ++traceTable.request;
  const params = new URLSearchParams({limit:"500"});
  const hours = Number($("trace-window").value);
  if (hours) params.set("since",new Date(Date.now()-hours*3600000).toISOString());
  const list = $("trace-list");
  $("trace-pager").replaceChildren();
  $("trace-stats").replaceChildren();
  traceTable.items = [];
  traceTable.total = 0;
  list.replaceChildren(el("div","trace-empty","正在读取调用记录…"));
  try {
    const [data] = await Promise.all([api("GET","/platform/v1/traces?"+params), state.agentsReady]);
    if (traceTable.request !== request) return;
    traceTable.total = data.overview.traces;
    traceTable.items = data.traces.map(describeTrace);
    renderTraceTable();
  } catch (e) {
    if (traceTable.request === request) list.replaceChildren(el("div","trace-empty","读取失败 · "+e.message));
  }
}

function setupTraceTable() {
  $("trace-search-box").prepend(icon("search"));
  $("trace-rows").onclick = () => traceMode(false);
  $("trace-groups").onclick = () => traceMode(true);
  $("trace-window").onchange = () => loadTraces();
  for (const id of ["trace-search","trace-kind","trace-status"]) {
    $(id).oninput = () => renderTraceTable();
  }
}
