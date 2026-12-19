// The server always loads and validates a stored version before restoring it.
function releaseChanges(current, next) {
  function canonical(value) {
    if (Array.isArray(value)) return value.map(canonical);
    if (!value || typeof value !== "object") return value;
    return Object.fromEntries(Object.keys(value).sort().map(k=>[k,canonical(value[k])]));
  }
  return [...new Set([...Object.keys(current),...Object.keys(next)])]
    .filter(k=>JSON.stringify(canonical(current[k]))!==JSON.stringify(canonical(next[k])));
}

function releaseDiff(current, next, left, right) {
  const fields = {
    display_name:"展示名称", description:"描述", system_prompt:"系统提示词", model:"模型", tools:"工具",
    mcp:"MCP 绑定", skills:"Skill 绑定", knowledge:"知识库", runtime:"运行环境", authz:"鉴权",
    confirmation:"二次确认", visibility:"可见范围", subagents:"子 Agent", limits:"用量上限",
  };
  const section = el("div","release-diff");
  for (const key of releaseChanges(current,next)) {
    const row = el("section");
    row.append(el("strong","",fields[key] || key));
    for (const [label,obj] of [[left,current],[right,next]]) {
      const value = obj[key];
      const text = value === undefined ? "未配置" : typeof value === "string" ? value || "（空）" : JSON.stringify(value,null,2);
      const cell = el("div");
      cell.append(el("span","hint",label),el("pre","",text));
      row.append(cell);
    }
    section.append(row);
  }
  if (!section.children.length) section.append(el("div","hint","两个版本的配置相同。"));
  return section;
}

function openReleases(agent) {
  const path = "/platform/v1/agents/"+encodeURIComponent(agent.name);
  const current = agent.definition, version = agent.version;
  const box = el("div","wizard release-editor"), head = el("div","wizard-head");
  const tabs = el("div","tabs"), edit = el("button","","编辑信息"), history = el("button","","历史版本");
  tabs.append(edit,history);
  head.append(el("h2","wizard-title",(current.display_name||agent.name)+" · v"+version),tabs);
  const body = el("div","wizard-body"), foot = el("div","wizard-foot");
  const cancel = el("button","btn ghost","关闭"), submit = el("button","btn primary","核对修改");
  const status = el("span","hint");
  status.setAttribute("role","status");
  foot.append(cancel,status,el("span","spacer"),submit);
  box.append(head,body,foot);
  $("wizard").replaceChildren(box);
  $("wizard").classList.remove("hidden");
  let request = 0;
  const active = id => box.isConnected && request===id;
  cancel.onclick = closeWizard;

  function mode(editing) {
    request++;
    edit.setAttribute("aria-pressed",editing);
    history.setAttribute("aria-pressed",!editing);
    status.textContent = "";
    submit.hidden = agent.status==="archived";
    submit.disabled = !editing;
    submit.onclick = null;
    body.replaceChildren();
    return request;
  }

  async function publish(method,url,definition) {
    for (const control of box.querySelectorAll("button,select")) control.disabled = true;
    status.textContent = "正在校验并发布…";
    try {
      const result = await api(method,url+"?expected_version="+version,definition);
      if (!box.isConnected) return;
      closeWizard();
      toast("已发布 v"+result.version);
      await loadAgents();
      openAgent(agent.name);
    } catch (err) {
      for (const control of box.querySelectorAll("button,select")) control.disabled = false;
      status.textContent = err.message;
    }
  }

  const draft = {...current};
  edit.onclick = () => {
    mode(true);
    const fields = [["display_name","展示名称",100],["description","描述",1000],
      ["system_prompt","系统提示词",current.runtime?.harness && current.runtime.harness!=="deerflow"?16000:200000]];
    for (const [name,label,max] of fields) {
      const field = el("label","field");
      const input = el(name==="system_prompt"?"textarea":"input");
      input.name = name;
      input.value = draft[name] || "";
      input.maxLength = max;
      if (input.tagName==="TEXTAREA") input.rows = 10;
      input.oninput = () => { draft[name] = name==="display_name" ? input.value.trim() || null : input.value; };
      field.append(el("span","",label),input);
      body.append(field);
    }
    submit.textContent = "核对修改";
    submit.onclick = () => {
      if (!draft.system_prompt?.trim()) { status.textContent = "系统提示词不能为空"; return; }
      if (!releaseChanges(current,draft).length) { status.textContent = "尚未修改"; return; }
      const back = el("button","btn sm","返回编辑");
      back.onclick = edit.onclick;
      body.replaceChildren(releaseDiff(current,draft,"当前 v"+version,"待发布"),back);
      status.textContent = "将创建新版本";
      submit.textContent = "确认发布";
      submit.onclick = () => publish("PUT",path,draft);
    };
  };

  history.onclick = async () => {
    const id = mode(false);
    submit.textContent = "恢复并发布";
    status.textContent = "读取历史版本…";
    try {
      const data = await api("GET",path+"/versions");
      if (!active(id)) return;
      if (data.current_version!==version) throw Error("版本已变更，请重新打开 Agent。");
      const versions = data.versions.filter(v=>v<version);
      status.textContent = "";
      if (!versions.length) {
        body.append(el("p","hint","当前是首个可用版本，发布修改后可在这里查看差异。"));
        return;
      }
      const select = el("select"), stamp = el("span","hint"), diff = el("div");
      select.setAttribute("aria-label","历史版本");
      for (const v of versions) select.add(new Option("v"+v,v));
      const toolbar = el("div","lab-toolbar");
      toolbar.append(select,stamp);
      body.append(toolbar,diff);
      select.onchange = async () => {
        const seq = ++request, target = select.value;
        submit.disabled = true;
        status.textContent = "";
        stamp.textContent = "";
        diff.textContent = "正在读取差异…";
        try {
          const old = await api("GET",path+"/versions/"+target);
          if (!active(seq)) return;
          if (old.current_version!==version) throw Error("版本已变更，请重新打开 Agent。");
          stamp.textContent = new Date(old.created_at).toLocaleString("zh-CN");
          diff.replaceChildren(releaseDiff(current,old.definition,"当前 v"+version,"历史 v"+target));
          submit.disabled = !releaseChanges(current,old.definition).length;
          status.textContent = "保留历史，生成 v"+(version+1);
          submit.onclick = () => {
            if (confirm("恢复 v"+target+" 的全部配置并发布为新版本？请核对工具权限和二次确认策略。")) {
              publish("POST",path+"/versions/"+target+"/restore");
            }
          };
        } catch (err) { if (active(seq)) diff.textContent = err.message; }
      };
      await select.onchange();
    } catch (err) { if (active(id)) status.textContent = err.message; }
  };
  if (agent.status==="archived") edit.disabled = true;
  history.click();
}
