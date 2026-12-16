// SVG geometry is local, including the agent avatars. API values are always text.
const paths = {
  agents:"M5 3h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2ZM3 9h18M9 9v12",
  lab:"M9 3h6M10 3v6L4 19a1.4 1.4 0 0 0 1.2 2h13.6a1.4 1.4 0 0 0 1.2-2L14 9V3M8 13h8",
  models:"m12 2 9 5v10l-9 5-9-5V7l9-5ZM3 7l9 5 9-5M12 12v10",
  mcp:"m14 4 6 6M16 6l3-3M18 8l3-3M13 7l-2 2 4 4 2-2M3 21l5-5M5 13l5 5 3-3-5-5-3 3Z",
  skills:"M12 3q1 9 9 9-8 0-9 9-1-9-9-9 8 0 9-9ZM19 2v5M16.5 4.5h5",
  knowledge:"M12 6Q8 3 3 4v15q5-1 9 2 4-3 9-2V4q-5-1-9 2v15",
  channels:"M8 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0ZM22 5a3 3 0 1 1-6 0 3 3 0 1 1 6 0ZM22 19a3 3 0 1 1-6 0 3 3 0 1 1 6 0ZM8 11l8-5M8 13l8 5",
  alerts:"M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9M13.7 21a2 2 0 0 1-3.4 0",
  traces:"M2 12h5l3-9 4 18 3-9h5",
  logs:"M6 3h12a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2ZM8 8h8M8 12h8M8 16h5",
  workspace:"M3 21h18M5 21V5l10-2v18M15 9h4v12M9 8h2M9 12h2M9 16h2",
  menu:"M3 5h18M3 12h18M3 19h18",plus:"M12 4v16M4 12h16",
  grid:"M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  list:"M3 5h1m4 0h13M3 12h1m4 0h13M3 19h1m4 0h13",
  refresh:"M20 10a8 8 0 0 0-14-4L3 9m0-5v5h5m-4 5a8 8 0 0 0 14 4l3-3m0 5v-5h-5",
  search:"M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0ZM16 16l5 5",
  upload:"M12 16V3m-5 5 5-5 5 5M4 15v5h16v-5",
  arrow:"M5 12h14m-6-6 6 6-6 6", chat:"M21 11.5a9 9 0 0 1-13 8L3 21l1.4-5A9 9 0 1 1 21 11.5ZM8 11h.2m3.8 0h.2m3.8 0h.2",
  check:"M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0Zm-13 0 3 3 5-6",
  token:"m13 2-10 12h8l-1 8 11-13h-9l1-7Z",
  bot:"M12 3v4M9 3h6M6 7h12a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V9a2 2 0 0 1 2-2ZM9 12v3m6-3v3M2 12v3m20-3v3",
  clock:"M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0Zm-9-5v5l3 2",
};
function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg","svg");
  svg.setAttribute("viewBox","0 0 24 24");
  svg.setAttribute("class","ico");
  svg.setAttribute("aria-hidden","true");
  const path = document.createElementNS(svg.namespaceURI, "path");
  path.setAttribute("d", paths[name]);
  svg.append(path);
  return svg;
}
function avatar(name) {
  const sprites = [
    ["#e4edff","#4869ee","M7 1h2v3h3v1h2v2h2v5h-2v2h-2v1H4v-1H2v-2H0V7h2V5h2V4h3z"],
    ["#efe8ff","#8552dd","M3 2h2v2h6V2h2v2h-1v1h2v2h2v6h-2v-3h-1v4h-2v-2H5v2H3v-4H2v3H0V7h2V5h2V4H3z"],
    ["#def6ee","#119f83","M2 2h3v2h6V2h3v4h1v6h-2v2H3v-2H1V6h1Z"],
    ["#fff0d7","#ef902d","M4 3h8v1h2v2h1v8h-2v-2h-2v2H9v-2H7v2H5v-2H3v2H1V6h1V4h2Z"],
    ["#ffe5eb","#e95a80","M2 1h3v2H4v2h8V3h-1V1h3v5h1v6h-2v1h-1v2h-2v-2H6v2H4v-2H3v-1H1V6h1Z"],
    ["#ddf4ff","#218ec5","M6 2h4v2h2v1h2v3h2v4h-2v-1h-2v2h2v1h-4v-2H6v2H2v-1h2v-2H2v1H0V8h2V5h2V4h2Z"],
  ];
  const hash = [...name].reduce((a,c) => (a*31+c.charCodeAt(0))>>>0,0);
  const [bg, ink, d] = sprites[hash % 229 % sprites.length];
  const node = el("span","acard-icon");
  node.style.background = bg;
  node.innerHTML = '<svg viewBox="0 0 16 16" shape-rendering="crispEdges" aria-hidden="true"><path fill="'+ink+'" d="'+d+'"/><path fill="#fff" d="M4 7h3v3H4zM9 7h3v3H9z"/><path fill="#20223b" d="M5 8h2v2H5zM10 8h2v2h-2z"/></svg>';
  return node;
}

const statuses = {all:"全部",published:"已发布",draft:"草稿",failed:"发布失败",archived:"已归档"};
function renderAgents() {
  const tabs = $("agent-tabs");
  tabs.replaceChildren();
  for (const [status, name] of Object.entries(statuses)) {
    const count = state.agents.filter(a => status === "all" || a.status === status).length;
    if (!count && status === "archived" && status !== state.status) continue;
    const button = el("button", "", name);
    button.append(el("span","count",count));
    button.setAttribute("aria-pressed",status === state.status);
    button.onclick = () => { state.status = status; renderAgents(); };
    tabs.append(button);
  }
  const grid = $("agent-grid");
  grid.replaceChildren();
  const sort = $("agent-sort").value;
  const rows = state.agents.filter(a => {
    const d = a.definition || {};
    return (state.status === "all" || a.status === state.status) &&
      [a.name,d.display_name,d.model?.ref,d.description].some(t => t?.toLowerCase().includes(state.filter.toLowerCase()));
  }).sort((a,b) => sort === "name" ? a.name.localeCompare(b.name) :
    Date.parse(b[sort+"_at"]) - Date.parse(a[sort+"_at"]));
  $("agent-empty").hidden = !!rows.length;
  $("empty-title").textContent = state.agents.length ? "没有符合条件的 Agent" : "还没有 Agent";
  $("empty-create").textContent = state.agents.length ? "清除筛选" : "创建第一个 Agent";
  rows.forEach(a => {
    const d = a.definition || {};
    const card = el("button", "acard");
    card.dataset.agent = a.name;
    card.title = d.description || a.name;
    const top = el("div","acard-top");
    const copy = el("div","acard-copy");
    copy.append(el("strong","acard-name",d.display_name || a.name),el("span","acard-model",d.model?.ref || "默认模型"));
    top.append(avatar(a.name),copy,el("span","badge " + a.status,statuses[a.status] || a.status));
    const tags = el("div","tags");
    if (d.description) tags.append(el("span","acard-desc",d.description));
    else {
      const bindings = [["mcp","MCP",d.mcp?.installations],["skills","Skill",d.skills?.enabled],["knowledge","知识库",d.knowledge?.bases]];
      for (const [symbol,label,items] of bindings) {
        if (!items?.length) continue;
        const tag = el("span","tag",label+" "+items.length);
        tag.prepend(icon(symbol));
        tags.append(tag);
      }
      if (!tags.children.length) tags.append(el("span","tag","DeerFlow"));
      tags.append(el("span","version","v"+a.version));
    }
    const updated = new Date(a.updated_at);
    const date = el("span","edited",updated.toLocaleString("zh-CN",{month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit"})+" 更新");
    date.title = updated.toLocaleString("zh-CN");
    date.prepend(icon("clock"));
    const action = el("span","card-action",a.status === "published" ? "对话" : "查看详情");
    action.append(icon("arrow"));
    const foot = el("div","acard-foot");
    foot.append(date,action);
    card.append(top,tags,foot);
    card.onclick = () => openAgent(a.name);
    grid.append(card);
  });
}
async function renderStats() {
  // Only the token number needs a round trip. Paint the other three from
  // memory and leave a placeholder, so the strip is never an empty white
  // card while /usage is in flight.
  const usage = api("GET","/platform/v1/usage").then((r) => r.used).catch(() => null);
  const paint = (used) => {
    const stats = [
      ["bot","Agent 总数",state.agents.length],["check","已发布",state.agents.filter(a=>a.status==="published").length],
      ["models","可用模型",state.models.length],
      ["token","Token 用量 · 24h", used === undefined ? "…" : used === null ? "—" : used.toLocaleString("en-US")]
    ];
    const strip = $("stat-strip");
    strip.removeAttribute("aria-busy");
    strip.replaceChildren(...stats.map(([key,label,n]) => {
      const tile = el("div","stat");
      const badge = el("div","stat-icon "+key);
      badge.append(icon(key));
      const copy = el("div");
      copy.append(el("div","stat-label",label),el("div","stat-value",n));
      tile.append(badge,copy);
      return tile;
    }));
  };
  paint(undefined);
  paint(await usage);
}

let labReport = null;
const sandboxNames = {local:"本机进程", seatbelt:"macOS Seatbelt", docker:"Docker · runc"};
const harnessNames = {deerflow:"DeerFlow",dsh:"DeepSeek Harness",pi:"Pi Agent"};
function validateReport(r) {
  if (r?.schema !== 1 || !Number.isFinite(Date.parse(r.time))) throw Error("无效的报告格式");
  const boxes = Object.keys(r.sandboxes), loops = Object.keys(r.matrix);
  if (!boxes.length || !loops.length) throw Error("缺少评测数据");
  for (const key of boxes) {
    const b = r.sandboxes[key];
    if (!Object.hasOwn(sandboxNames,key) || !Array.isArray(b.samples) || !b.samples.length ||
        ![b.cold_ms,b.warm_ms].every(n=>Number.isFinite(n) && n>=0)) throw Error("无效的沙箱数据");
    for (const h of loops) {
      const cell = r.matrix[h][key];
      if (!Object.hasOwn(harnessNames,h) || !Array.isArray(cell?.results) || !cell.results.length ||
          !cell.results.every(item=>typeof item.passed === "boolean")) throw Error("缺少框架数据");
    }
  }
  return r;
}
async function loadLab() {
  try {
    if (!labReport) {
      const result = validateReport(await (await fetch("/lab-results.json",{cache:"no-store"})).json());
      labReport ??= result;
    }
    showLab($("lab-sandbox").getAttribute("aria-pressed")==="true");
  } catch {
    $("lab-body").textContent = "未找到评测快照，请导入 matrix.py 生成的 JSON 报告。";
  }
}
async function importLab(ev) {
  const file = ev.target.files[0];
  if (!file) return;
  try {
    if (file.size > 1024*1024) throw Error("文件过大");
    labReport = validateReport(JSON.parse(await file.text()));
    showLab(true);
    toast("已在本地载入报告，刷新可恢复内置快照");
  } catch { toast("无法读取报告，请选择 matrix.py 导出的 JSON 文件",true); }
  finally { ev.target.value = ""; }
}
function showLab(sandbox) {
  $("lab-sandbox").setAttribute("aria-pressed",sandbox);
  $("lab-harness").setAttribute("aria-pressed",!sandbox);
  if (!labReport) return;
  const {time,sandboxes,matrix} = labReport;
  $("lab-date").textContent = "离线快照 · "+new Date(time).toLocaleString("zh-CN");
  const body = $("lab-body");
  body.replaceChildren();
  const boxes = Object.keys(sandboxes), loops = Object.keys(matrix);
  if (sandbox) {
    const chart = el("div","lab-panel");
    const head = el("div","lab-toolbar");
    head.append(el("h2","","订单查询耗时"),el("span","spacer"));
    const picker = el("select");
    picker.setAttribute("aria-label","耗时类型");
    picker.append(new Option("新建环境","cold_ms"),new Option("复用环境","warm_ms"));
    head.append(picker);
    const bars = el("div","bars");
    const draw = () => {
      const max = Math.max(...boxes.map(k=>sandboxes[k][picker.value]),0.001);
      bars.replaceChildren(...boxes.map(key=>{
        const value = sandboxes[key][picker.value];
        const row = el("div","measure "+key);
        const track = el("div","track"), bar = el("div","bar");
        bar.style.width = value/max*100+"%";
        track.append(bar);
        row.append(el("span","",sandboxNames[key]),track,el("b","",value.toFixed(3)+" ms"));
        return row;
      }));
    };
    picker.onchange = draw;
    draw();
    chart.append(head,bars,el("div","hint","每组 "+[...new Set(boxes.map(k=>sandboxes[k].samples.length))].join(" / ")+" 次，取中位数。新建含环境启动和首次查询，复用仅计第二次查询。"));
    body.append(chart);
  }
  const panel=el("div","lab-panel");
  panel.append(el("h2","",sandbox ? "Harness × Sandbox" : "执行框架检查"));
  const scroller=el("div","table-wrap"), table=el("table");
  const header=table.insertRow();
  const titles = sandbox ? ["执行环境", ...loops.map(h=>harnessNames[h]), "工作区与限制"] :
    ["执行框架","单轮对话","会话分离","上下文保持","工具回传","构建标识"];
  titles.forEach(t=>header.append(el("th","",t)));
  const score = (row, items) => {
    const n = items.filter(i=>i.passed).length;
    const ok = n === items.length && n>0;
    row.insertCell().append(el("span","badge "+(ok?"ok":"err"),items.length ? n+" / "+items.length : "未测试"));
  };
  if (sandbox) {
    for (const b of boxes) {
      const row = table.insertRow();
      row.insertCell().textContent = sandboxNames[b];
      loops.forEach(h=>score(row,matrix[h][b].results));
      row.insertCell().textContent = {local:"临时目录 · 无额外隔离",seatbelt:"限制写入 · 禁网",docker:"临时卷 · 只读根目录 · 禁网"}[b];
    }
  } else {
    for (const h of loops) {
      const row=table.insertRow();
      row.insertCell().textContent=harnessNames[h];
      const all = boxes.flatMap(b=>matrix[h][b].results);
      for (const key of ["single","isolation","resume","tool"]) score(row,all.filter(r=>r.case===key));
      row.insertCell().textContent=String(matrix[h][boxes[0]].build).split(":").pop().slice(0,12);
    }
  }
  for (const row of [...table.rows].slice(1)) {
    [...row.cells].forEach((cell,index) => cell.dataset.label = titles[index]);
  }
  scroller.append(table);
  panel.append(scroller,el("div","hint","单元格显示通过数 / 检查数。模型使用固定回复，工具在所选环境中执行。结果仅反映本次功能测试。"));
  body.append(panel);
}
