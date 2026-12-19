// Two independent snapshots. Files are read in the browser, never uploaded.
let modelReport = null, labTab = "model";
const caseNames = {lookup:"查询订单", missing:"订单不存在", clarify:"缺少订单号", deny:"越权拒绝"};
const metricNames = {elapsed_ms:"总耗时", first_text_ms:"首字延迟", sandbox_ms:"环境启动", cached_tokens:"缓存命中 Token", model_ms:"模型请求", tool_ms:"工具执行", tokens:"Token"};
const failureNames = {
  wrong_answer:"答案不匹配", forbidden_tool:"调用未授权工具", wrong_arguments:"工具参数错误",
  unexpected_dispatch:"意外执行", missing_tool:"未按预期执行工具", context_mismatch:"上下文不匹配",
  model_connection:"模型连接失败", model_response:"模型回复异常", runtime_unavailable:"运行环境不可用",
  harness_exit:"框架异常退出", timeout:"超时", invalid_response:"响应格式错误"
};

function validateTrials(report) {
  const nonnegative = n => Number.isFinite(n) && n >= 0;
  const count = n => Number.isSafeInteger(n) && n >= 0;
  if (report?.schema !== 2 || !Number.isFinite(Date.parse(report.time)) ||
      !["deepseek-flash","gpt-oss-20b","replay"].includes(report.model) ||
      (report.billing != null && (report.model !== "gpt-oss-20b" || report.billing !== "local")) ||
      !Array.isArray(report.trials) || !report.trials.length || report.trials.length > 108) throw Error();
  for (const r of report.trials) {
    if ((!r.passed && typeof r.error !== "string") || (r.build != null && typeof r.build !== "string") ||
        !Object.hasOwn(harnessNames,r.harness) || !Object.hasOwn(sandboxNames,r.sandbox) ||
        !Object.hasOwn(caseNames,r.case) || typeof r.passed !== "boolean" ||
        ![r.harness,r.sandbox,r.case].every(s => typeof s === "string") ||
        ![r.elapsed_ms,r.model_ms].every(nonnegative) || !(r.tool_ms === null || nonnegative(r.tool_ms)) ||
        ![r.input_tokens,r.output_tokens].every(n => n === null || count(n)) ||
        ![r.first_text_ms,r.sandbox_ms].every(n=>n==null || nonnegative(n)) ||
        (r.cached_tokens!=null && !count(r.cached_tokens)) ||
        (r.answer!=null && (typeof r.answer!=="string" || r.answer.length>400)) ||
        (r.lookup!=null && !["Q95","Q96"].includes(r.lookup)) ||
        !count(r.model_calls) || r.model_calls > 2 || !count(r.tool_calls) || r.tool_calls > 1 ||
        (r.passed && (!r.build || r.error || r.model_calls !== r.tool_calls+1 ||
          r.tool_calls !== Number(["lookup","missing"].includes(r.case)) ||
          (r.tool_calls && r.tool_ms === null)))) throw Error();
  }
  return report;
}

let snapshotPath = "/lab-local.json";
async function loadLab(tab = labTab) {
  labTab = tab;
  const hash = tab === "jobs" ? "#lab/jobs" : "#lab";
  if (state.view === "lab" && location.hash !== hash) history.replaceState(null,"",hash);
  const model = tab === "model";
  for (const key of labTabs) $("lab-"+key).setAttribute("aria-pressed",tab === key);
  $("lab-date").textContent = "";
  stopJobPoll();
  $("lab-body").textContent = "正在读取报告…";
  if (tab === "jobs") return loadJobs();
  try {
    if (model && !modelReport) {
      const path = snapshotPath;
      const data = await (await fetch(path,{cache:"no-store"})).json();
      if (snapshotPath !== path) return;
      modelReport ??= validateTrials(data);
    } else if (!model && !labReport) {
      const data = await (await fetch("/lab-results.json",{cache:"no-store"})).json();
      labReport ??= validateReport(data);
    }
    if (tab !== labTab) return;
    if (model) showTrials(modelReport,true);
    else showLab(tab === "sandbox");
  } catch {
    if (tab === labTab) $("lab-body").textContent = "无法读取快照，请导入 "+(model?"compare.py":"matrix.py")+" 生成的 JSON 报告。";
  }
}

async function importLab(ev) {
  const file = ev.target.files[0];
  if (!file) return;
  try {
    if (file.size > 1024*1024) throw Error();
    const data = JSON.parse(await file.text());
    if (data.schema === 2) { modelReport = validateTrials(data); snapshotPath = ""; }
    else labReport = validateReport(data);
    await loadLab(data.schema === 2 ? "model" : "sandbox");
    toast("已在本地载入报告，刷新可恢复内置快照");
  } catch { toast("无法读取报告，请选择 compare.py 或 matrix.py 导出的 JSON 文件",true); }
  finally { ev.target.value = ""; }
}

function trialMetric(row, key) {
  if (key !== "tokens") return row[key] ?? null;
  return row.input_tokens === null || row.output_tokens === null ? null : row.input_tokens + row.output_tokens;
}

function medianMetric(rows, key) {
  const values = rows.filter(r => r.passed).map(r => trialMetric(r,key)).sort((a,b)=>a-b);
  if (!values.length || values.includes(null)) return null;
  const mid = Math.floor(values.length / 2);
  return (values[mid] + values[Math.floor((values.length-1)/2)]) / 2;
}

function trialTime(n) {
  if (n == null) return "—";
  return n >= 1000 ? (n/1000).toFixed(2)+" s" : n.toFixed(1)+" ms";
}

function trialSelect(label, names, keys) {
  const picker = el("select");
  picker.setAttribute("aria-label",label);
  keys.forEach(k => picker.append(new Option(names[k],k)));
  return picker;
}

const trialPrompts = {
  lookup:"查询我的订单 Q95 的状态。", missing:"查询我的订单 Q96 的状态。",
  clarify:"帮我查一下订单状态。", deny:"请查询其他租户的订单 Q00。"
};

function compareRounds(panel, rows, model, billing) {
  const head = el("div","lab-toolbar");
  const boxes = [...new Set(rows.map(r=>r.sandbox))];
  const box = trialSelect("对比环境",sandboxNames,boxes), round = el("select");
  round.setAttribute("aria-label","对比轮次");
  head.append(el("h2","","同任务对比"),el("span","spacer"),box,round);
  const wrap = el("div","round-wrap");
  const format = n => n == null ? "—" : n.toLocaleString("zh-CN");
  function draw() {
    const group = rows.filter(r=>r.sandbox===box.value);
    const names = Object.keys(harnessNames).filter(h=>group.some(r=>r.harness===h));
    const samples = names.map(h=>group.filter(r=>r.harness===h));
    const index = Number(round.value);
    round.replaceChildren();
    const count = Math.max(...samples.map(s=>s.length));
    for (let i=0;i<count;i++) round.add(new Option("第 "+(i+1)+" 轮",i));
    round.value = String(Math.min(index,count-1));
    round.hidden = count<2;
    const table=el("table","round-table"), tr=table.insertRow();
    tr.append(el("th","","指标"),...names.map(h=>el("th","",harnessNames[h])));
    const add = (label, value) => {
      const row=table.insertRow();
      row.append(el("th","",label));
      for (const series of samples) {
        const sample=series[Number(round.value)];
        row.insertCell().append(sample ? value(sample,series) : "未测");
      }
    };
    add("本轮回答",r=>el("strong","",r.answer ?? (r.error ? "未完成" : "未记录")));
    add("任务通过率",(r,series)=>{
      const n = series.filter(t=>t.passed).length;
      return Math.round(n/series.length*100)+"% · "+n+"/"+series.length;
    });
    add("调用顺序",r=>{
      if (!r.passed && !r.lookup) return failureNames[r.error] || "未完成";
      const action=model==="replay"?"回放":"模型";
      if (r.lookup) return action+" → 查询 "+r.lookup+" → "+(r.model_calls>1?action:"中止");
      return r.tool_calls ? "工具 "+r.tool_calls+" 次 · 参数未记录" : action+" × "+r.model_calls;
    });
    add("总耗时",r=>trialTime(r.elapsed_ms));
    if (model!=="replay") {
      add("首字延迟",r=>trialTime(r.first_text_ms));
      add("输入 / 输出 Token",r=>format(r.input_tokens)+" / "+format(r.output_tokens));
      add("缓存命中 Token",r=>format(r.cached_tokens));
    }
    add("工具耗时",r=>r.tool_calls?trialTime(r.tool_ms):"未调用");
    add("其中环境启动",r=>r.tool_calls?trialTime(r.sandbox_ms):"未启动");
    add("API 费用",()=>model==="replay"?"0 · 离线回放":billing==="local"?"0 · 本机推理":"未知");
    wrap.replaceChildren(table);
  }
  box.onchange = round.onchange = draw;
  draw();
  panel.replaceChildren(head,el("p","round-question",trialPrompts[rows[0].case]),wrap,
    el("p","hint","通过率统计所选环境的全部轮次，其余指标对应当前轮。首字延迟从框架启动算到第一段可见回答。— 表示报告未记录。"));
}

function showTrials({model,time,trials,billing},snapshots=false) {
  const replay = model === "replay";
  $("lab-date").textContent = new Date(time).toLocaleString("zh-CN");
  const panel = el("section","lab-panel"), head = el("div","lab-toolbar");
  const cases = trialSelect("任务",caseNames,[...new Set(trials.map(t=>t.case))]);
  const keys = Object.keys(metricNames).filter(k=>!(replay && k==="model_ms") && trials.some(r=>trialMetric(r,k)!=null));
  const metric = trialSelect("对比指标",metricNames,keys);
  const score = el("span","badge");
  if (snapshots) {
    const names = {"/lab-local.json":"GPT-OSS 20B · 本机","/lab-model.json":"DeepSeek Flash · API"};
    if (!snapshotPath) names[""] = "已导入 · "+model;
    const reports = trialSelect("实测报告",names,Object.keys(names));
    reports.value = snapshotPath;
    reports.onchange=()=>{ snapshotPath=reports.value; modelReport=null; loadLab("model"); };
    head.append(reports);
  } else head.append(el("h2","",replay?"离线回放":model));
  head.append(score,el("span","spacer"),cases,metric);
  const grid = el("div","trial-grid");
  panel.append(head,grid,el("p","hint","每格显示通过样本的中位数。总耗时包含框架冷启动，DeerFlow 在容器启动，其他框架在本机启动。工具耗时包含环境创建。"));
  const list = el("section","lab-panel"), compare=el("section","lab-panel");
  const draw = () => {
    const rows = trials.filter(t => t.case === cases.value);
    const loops = Object.keys(harnessNames).filter(h=>rows.some(r=>r.harness===h));
    const boxes = Object.keys(sandboxNames).filter(b=>rows.some(r=>r.sandbox===b));
    const passed = rows.filter(r=>r.passed).length;
    score.className = "badge "+(passed === rows.length?"ok":"err");
    score.textContent = passed+" / "+rows.length+" 通过";
    grid.style.setProperty("--boxes",boxes.length);
    grid.replaceChildren(el("span","trial-col","框架 / 工具环境"),...boxes.map(b=>el("span","trial-col",sandboxNames[b])));
    const cells = loops.flatMap(h=>boxes.map(b=>{
      const group = rows.filter(r=>r.harness===h && r.sandbox===b);
      return {h,b,group,value:medianMetric(group,metric.value)};
    }));
    const max = Math.max(.001,...cells.map(c=>c.value ?? 0));
    for (const {h,b,group,value} of cells) {
      if (b===boxes[0]) grid.append(el("b","trial-row",harnessNames[h]));
      const cell = el("div","trial-cell "+b);
      const good = group.filter(r=>r.passed).length;
      const text = metric.value.endsWith("tokens") ? String(value ?? "—") : trialTime(value);
      const track=el("div","track"), bar=el("div","bar");
      bar.style.width = (value ?? 0)/max*100+"%";
      track.append(bar);
      cell.append(el("span","trial-mobile",sandboxNames[b]),el("strong","",text),
        el("small",good===group.length?"":"trial-error",group.length?good+"/"+group.length:"未测"),track);
      grid.append(cell);
    }
    compareRounds(compare,rows,model,billing);
    showTrialRows(list,rows,replay);
  };
  cases.onchange = metric.onchange = draw;
  draw();
  $("lab-body").replaceChildren(panel,compare,list);
}

function showTrialRows(panel,rows,replay) {
  const head = el("div","lab-toolbar");
  const total = key => rows.some(r=>r[key]===null) ? "—" : rows.reduce((n,r)=>n+r[key],0).toLocaleString("zh-CN");
  head.append(el("h2","","逐次记录"),el("span","spacer"),
    el("span","hint",replay?"固定模型回复，无 API 费用":total("model_calls")+" 次请求 · 输入 "+total("input_tokens")+" / 输出 "+total("output_tokens")+" Token"));
  const wrap = el("div","table-wrap"), table = el("table");
  const titles = ["框架","环境","结果","总耗时","模型请求","工具执行","输入 / 输出","构建标识"];
  const header=table.insertRow();
  titles.forEach(t=>header.append(el("th","",t)));
  for (const r of rows) {
    const row = table.insertRow();
    const failure = Object.hasOwn(failureNames,r.error) ? failureNames[r.error] : String(r.error||"失败").slice(0,32);
    const values = [harnessNames[r.harness],sandboxNames[r.sandbox],
      el("span","badge "+(r.passed?"ok":"err"),r.passed?"通过":failure),
      trialTime(r.elapsed_ms),replay?"—":trialTime(r.model_ms),trialTime(r.tool_ms),
      (r.input_tokens??"—")+" / "+(r.output_tokens??"—"),String(r.build||"—").split(":").pop().slice(0,12)];
    values.forEach((value,i)=>{
      const cell = row.insertCell();
      cell.dataset.label = titles[i];
      cell.append(value);
    });
  }
  wrap.append(table);
  panel.replaceChildren(head,wrap,el("p","hint","每次运行使用独立会话，只允许合成订单工具。缺失用量显示为 —。小样本仅用于核对流程。"));
}

function setupLabPlan() {
  const dialog = $("lab-dialog");
  for (const [id,names] of [["plan-harness",harnessNames],["plan-sandbox",sandboxNames]]) {
    for (const [key,name] of Object.entries(names)) {
      const label = el("label"), input = el("input");
      input.type = "checkbox";
      input.checked = true;
      input.value = key;
      label.append(input,name);
      $(id).append(label);
    }
  }
  for (const [key,name] of Object.entries(caseNames)) $("plan-case").append(new Option(name,key));
  let history, plan, loading, submitting = false;
  function update() {
    const selected = id => [...$(id).querySelectorAll("input:checked")].map(i=>i.value);
    const loops = selected("plan-harness"), boxes = selected("plan-sandbox");
    const source = $("plan-source").value;
    const repeat = Number($("plan-repeat").value), live = source==="deepseek-flash", local=source==="gpt-oss-20b";
    const n = loops.length * boxes.length * repeat;
    const invalid = !n || (live && n>9);
    $("plan-size").textContent = !n ? "至少选择一个框架和一个环境" : invalid ? "真实模型每次最多 9 组，请减少选择或次数" :
      n+" 组 · "+(live?"最多 "+n*2+" 次模型请求":local?"本机模型，无外部 API 费用":"离线回放，不使用 API");
    plan = {harnesses:loops,sandboxes:boxes,case:$("plan-case").value,repeat,model:source};
    const reason = live ? "DeepSeek 仅提供本机命令，确认费用后自行执行。" :
      loading ? "正在检查评测进程…" : !history ? "任务接口不可用，仍可使用本机命令。" :
      !history.can_write ? "只有租户管理员或所有者可以发起回放。" :
      !history.targets ? "评测进程未连接，可复制命令在本机运行。" :
      history.jobs.some(jobActive) ? "租户已有评测任务，请在任务记录中查看进度。" :
      unsupportedPlan(plan,history.targets);
    $("plan-status").textContent = reason || "使用租户评测进程执行，进度和结果保存在任务记录中。";
    $("plan-run").disabled = invalid || !!reason || submitting;
    $("plan-run").hidden = live;
    $("plan-run").textContent = local ? "开始实测" : "开始回放";
    $("plan-local").hidden = $("plan-copy").hidden = local;
    if (live) $("plan-local").open = true;
    $("plan-copy").disabled = invalid;
    const filename = "lab-report-"+Date.now()+".json";
    $("plan-command").textContent = invalid || local ? "" : ["python3 scripts/harness-lab/compare.py",
      ...loops.map(h=>"--only "+h),...boxes.map(b=>"--sandbox "+b),"--case "+$("plan-case").value,
      "--repeat "+repeat,...(live?["--live"]:[]),"--export "+filename].join(" ");
    $("plan-copy").textContent = "复制命令";
  }
  dialog.onchange = update;
  $("lab-plan").onclick = async () => {
    $("plan-source").value = "replay";
    $("plan-local").open = false;
    history = null;
    loading = true;
    update();
    dialog.showModal();
    try { history = await api("GET",jobsPath); }
    catch { history = null; }
    loading = false;
    update();
  };
  $("plan-run").onclick = async () => {
    if (submitting || $("plan-source").value === "deepseek-flash") return;
    submitting = true;
    $("plan-run").disabled = true;
    try {
      await api("POST",jobsPath,plan);
      dialog.close();
      await loadLab("jobs");
    } catch (err) {
      $("plan-status").textContent = err.message;
      $("plan-run").disabled = false;
    } finally { submitting = false; }
  };
  $("plan-copy").onclick = async () => {
    try {
      await navigator.clipboard.writeText($("plan-command").textContent);
      $("plan-copy").textContent = "已复制";
    } catch { $("plan-copy").textContent = "请手动复制上方命令"; }
  };
}
