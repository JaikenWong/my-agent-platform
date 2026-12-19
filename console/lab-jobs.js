// The worker only accepts enums from the API. Local CLI commands never go over the wire.
const labTabs = ["model","jobs","sandbox","harness"];
const jobsPath = "/platform/v1/lab/jobs";
const jobNames = {queued:"排队中",running:"执行中",succeeded:"已通过",failed:"有失败",cancelled:"已取消",interrupted:"已中断"};
const jobActive = job => ["queued","running"].includes(job.status);
let pollTimer, jobRequest = 0;

function unsupportedPlan(plan,targets) {
  if (plan.model === "gpt-oss-20b" && targets.local_model !== plan.model) return "租户本机模型未连接，请改用离线回放或联系管理员。";
  const missing = [
    ...plan.harnesses.filter(h=>!targets.harnesses.includes(h)).map(h=>harnessNames[h]),
    ...plan.sandboxes.filter(b=>!targets.sandboxes.includes(b)).map(b=>sandboxNames[b]),
  ];
  return missing.length ? "请取消勾选当前进程不支持的选项 · "+missing.join("、") : "";
}

function stopJobPoll() {
  clearTimeout(pollTimer);
  jobRequest++;
}

function jobTime(job) {
  return new Date(job.created_at).toLocaleString("zh-CN",{hour12:false});
}

function jobButton(label,action) {
  const button = el("button","btn sm",label);
  button.onclick = async () => {
    button.disabled = true;
    try { await action(); }
    catch (err) { toast(err.message || "无法获取任务，请刷新重试",true); }
    finally { button.disabled = false; }
  };
  return button;
}

async function loadJobs() {
  stopJobPoll();
  const request = jobRequest;
  const body = $("lab-body");
  const current = () => request === jobRequest && labTab === "jobs" && state.view === "lab";
  try {
    const {targets,can_write,jobs} = await api("GET",jobsPath);
    if (!current()) return;
    const panel = el("section","lab-panel jobs-panel"), head = el("div","lab-toolbar");
    head.append(el("h2","","评测任务"),el("span","badge "+(targets?"ok":"mute"),targets?"进程在线":"未连接"),
      el("span","spacer"),el("span","hint","本租户最近 30 项"));
    const hint = targets ? targets.harnesses.map(h=>harnessNames[h]).join("、")+"  ×  "+
      targets.sandboxes.map(b=>sandboxNames[b]).join("、") :
      "请在评测机为此租户启动 worker。仍可查看历史或使用本机命令。";
    panel.append(head,el("p","hint",hint+(targets?.local_model?" · 本机模型 "+targets.local_model:"")));
    if (!jobs.length) panel.append(el("p","job-empty","暂无回放记录，点击「配置评测」选择框架和环境。"));
    for (const job of jobs) {
      const card = el("div","job-line"), info = el("div","job-info");
      const plan = job.plan;
      const label = el("div","lab-toolbar");
      const color = job.status==="succeeded" ? "ok" : jobActive(job) ? "draft" :
        job.status==="cancelled" ? "mute" : "err";
      label.append(el("b","",caseNames[plan.case]), el("span","badge "+color,jobNames[job.status]));
      const summary = (plan.model==="gpt-oss-20b"?"GPT-OSS 20B 实测 · ":"离线回放 · ")+plan.harnesses.map(h=>harnessNames[h]).join("、")+" × "+
        plan.sandboxes.map(b=>sandboxNames[b]).join("、")+" · 每组 "+plan.repeat+" 次";
      info.append(label,el("p","job-config",summary),el("p","hint",jobTime(job)+" · "+job.actor+" · "+job.id.slice(0,8)));
      if (job.status==="interrupted") info.append(el("p","hint","评测进程已断开，已完成的结果保留。"));
      const bar = el("progress");
      bar.value = job.completed;
      bar.max = job.total;
      bar.setAttribute("aria-label","已完成 "+job.completed+" / "+job.total);
      const progress = el("div","job-progress");
      progress.append(el("span","",job.completed+" / "+job.total+" 完成 · "+job.passed+" 通过"),bar);
      const controls = el("div","lab-toolbar");
      if (jobActive(job) && can_write) controls.append(jobButton("取消",async () => {
        if (!confirm("取消这次评测？已保存的结果会保留，正在执行的单组结果会被丢弃。")) return;
        await api("POST",jobsPath+"/"+job.id+"/cancel",{});
        await loadJobs();
      }));
      if (job.completed) {
        controls.append(jobButton("查看",()=>viewJob(job,jobs)));
        controls.append(jobButton("下载",async ()=>{
          const {report} = await api("GET",jobsPath+"/"+job.id);
          const a = el("a");
          a.href = URL.createObjectURL(new Blob([JSON.stringify(report,null,2)],{type:"application/json"}));
          a.download = "lab-"+job.id+".json";
          a.click();
          setTimeout(()=>URL.revokeObjectURL(a.href),1000);
        }));
      }
      card.append(info,progress,controls);
      panel.append(card);
    }
    body.replaceChildren(panel);
    if (jobs.some(jobActive)) pollTimer = setTimeout(()=>{ if (current()) loadJobs(); },1800);
  } catch (err) {
    if (current()) body.replaceChildren(el("p","lab-panel","无法加载评测任务 · "+err.message),
      jobButton("重新加载",loadJobs));
  }
}

async function viewJob(job,jobs) {
  stopJobPoll();
  const request = jobRequest;
  let detail;
  try { detail = await api("GET",jobsPath+"/"+job.id); }
  catch (err) { if (request===jobRequest) await loadJobs(); throw err; }
  if (request !== jobRequest || state.view !== "lab") return;
  const report = validateTrials(detail.report);
  showTrials(report);
  const header = el("div","lab-toolbar");
  header.append(jobButton("返回任务记录",()=>loadLab("jobs")),
    el("b","",caseNames[job.plan.case]+" · "+job.id.slice(0,8)),
    el("span","hint",jobNames[detail.status]+" · 已完成 "+detail.completed+" / "+detail.total),
    el("span","spacer"));
  const others = jobs.filter(j=>j.id!==job.id && j.completed && j.plan.case===job.plan.case && j.plan.model===job.plan.model);
  const delta = el("section","lab-panel");
  delta.hidden = true;
  if (others.length) {
    const compare = el("select");
    compare.setAttribute("aria-label","选择同任务基线");
    compare.append(new Option("对比另一条记录",""));
    others.forEach(j=>compare.append(new Option(jobTime(j)+" · "+j.id.slice(0,8),j.id)));
    compare.onchange = async () => {
      const id = compare.value;
      delta.hidden = !id;
      if (!id) return;
      delta.textContent = "正在加载基线…";
      try {
        const base = await api("GET",jobsPath+"/"+id);
        if (id === compare.value) showJobDelta(delta,report.trials,validateTrials(base.report).trials);
      } catch (err) { if (id===compare.value) delta.textContent = "基线读取失败 · "+err.message; }
    };
    header.append(compare);
  }
  $("lab-body").prepend(header,delta);
}

function showJobDelta(panel,current,base) {
  const wrap = el("div","table-wrap"), table = el("table"), header = table.insertRow();
  const titles = ["框架 / 工具环境","基线通过","本次通过","基线耗时","本次耗时","耗时变化","框架构建"];
  titles.forEach(t=>header.append(el("th","",t)));
  const score = rows=>rows.filter(r=>r.passed).length+" / "+rows.length;
  const build = rows=>[...new Set(rows.map(r=>r.build).filter(Boolean))].map(v=>v.split(":").pop().slice(0,10)).join(",") || "—";
  for (const [h,hName] of Object.entries(harnessNames)) {
    for (const [s,sName] of Object.entries(sandboxNames)) {
      const match = row=>row.harness===h && row.sandbox===s;
      const before = base.filter(match), after = current.filter(match);
      if (!before.length || !after.length) continue;
      const a = medianMetric(before,"elapsed_ms"), b = medianMetric(after,"elapsed_ms");
      const change = a && b!==null ? ((b-a)/a*100).toFixed(1)+"%" : "—";
      const tr = table.insertRow();
      const revision = build(before)===build(after) ? build(after) : build(before)+" → "+build(after);
      [hName+" / "+sName,score(before),score(after),trialTime(a),trialTime(b),change,revision].forEach((val,i)=>{
        const cell = tr.insertCell();
        cell.dataset.label = titles[i];
        cell.textContent = val;
      });
    }
  }
  wrap.append(table);
  panel.replaceChildren(el("h2","","相同组合对比"));
  if (table.rows.length>1) panel.append(wrap,el("p","hint","仅比较两份记录都有的组合。总耗时取通过样本中位数，变化按基线计算，包含冷启动。"));
  else panel.append(el("p","hint","两条记录没有相同的框架与工具环境组合。"));
}
