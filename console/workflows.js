"use strict";

// Only operator-approved references can run in the upstream extension. Never
// evaluate a script in the console. Keep free-form text entirely in args.
function workflowPlan(task,steps) {
  task = task.trim();
  if (!task || task.length > 2000) throw new Error("请填写任务，最多 2,000 字。");
  if (steps.length < 2 || steps.length > 6) throw new Error("请选择 2 至 6 个步骤。");
  const lines = [];
  const instructions = [];
  steps.forEach(({ref,instruction,pause},index) => {
    if (!/^[\w.-]{1,128}$/.test(ref || "")) throw new Error("第 " + (index+1) + " 步缺少有效的 Agent。");
    const text = instruction.trim();
    if (!text || text.length > 500) throw new Error("请填写第 " + (index+1) + " 步说明，最多 500 字。");
    instructions.push(text);
    if (index && pause) lines.push('await pause({stepId:"pause' + index + '"});');
    const id = "step" + (index+1);
    const previous = index ? ", previous:step" + index + ".output" : "";
    lines.push('const ' + id + ' = await agent({stepId:"' + id + '", agentRef:' + JSON.stringify(ref) +
      ', task:{task:args.task, instruction:args.instructions[' + index + ']' + previous + '}});');
  });
  lines.push("return step" + steps.length + ".output;");
  return {script:lines.join("\n"), args:{task,instructions}};
}

function workflowFile(title,text) {
  const block = el("div","workflow-file");
  const copy = el("button","btn sm","复制" + title);
  const area = el("textarea");
  area.readOnly = true;
  area.value = text;
  area.rows = Math.min(9,text.split("\n").length+2);
  area.setAttribute("aria-label",title);
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(text);
      copy.textContent = "已复制" + title;
    } catch {
      area.select();
      $("workflow-error").textContent = "无法自动复制，请复制选中的" + title + "。";
    }
  };
  block.append(copy,area);
  return block;
}

async function openWorkflowEditor() {
  const dialog = $("workflow-dialog");
  const list = $("workflow-steps");
  const error = $("workflow-error");
  const add = $("workflow-add");
  const preview = $("workflow-preview");
  const task = $("workflow-task");
  const reset = () => {
    $("workflow-export").hidden = true;
    $("workflow-files").replaceChildren();
    error.textContent = "";
  };
  dialog.onclose = () => { list.replaceChildren(); task.value = ""; reset(); };
  $("workflow-close").onclick = () => dialog.close();
  reset();
  add.disabled = preview.disabled = true;
  dialog.showModal();
  await state.agentsReady;
  if (!dialog.open) return;
  const agents = state.agents.filter(a => a.status === "published" && a.deerflow_agent_name &&
    (a.definition?.runtime?.harness || "deerflow") === "deerflow");
  if (!agents.length) {
    error.textContent = "请先发布一个 DeerFlow Agent。独立执行框架暂不支持这个插件。";
    return;
  }
  const steps = [
    {ref:agents[0].deerflow_agent_name,instruction:"整理与任务有关的事实和证据。"},
    {ref:(agents[1] || agents[0]).deerflow_agent_name,instruction:"核对上一步的依据，说明遗漏并给出结论。"},
  ];
  task.oninput = reset;
  function renderSteps() {
    reset();
    list.replaceChildren();
    add.disabled = steps.length >= 6;
    preview.disabled = false;
    steps.forEach((step,i) => {
      const section = el("div","workflow-step");
      const top = el("div","filter-bar");
      const select = el("select");
      select.setAttribute("aria-label","第 " + (i+1) + " 步 Agent");
      agents.forEach(a => {
        const title = a.definition?.display_name?.trim();
        const option = el("option","",title ? title + " · " + a.name : a.name);
        option.value = a.deerflow_agent_name;
        select.append(option);
      });
      select.value = step.ref;
      select.onchange = () => { step.ref = select.value; reset(); };
      const remove = el("button","btn sm ghost","移除");
      remove.disabled = steps.length <= 2;
      remove.onclick = () => {steps.splice(i,1); renderSteps();};
      top.append(el("b","","步骤 " + (i+1)), select,el("span","spacer"),remove);
      const instruction = el("textarea");
      instruction.value = step.instruction;
      instruction.maxLength = 500;
      instruction.placeholder = "本步要完成的工作";
      instruction.setAttribute("aria-label","第 " + (i+1) + " 步说明");
      instruction.rows = 2;
      instruction.oninput = () => { step.instruction = instruction.value; reset(); };
      section.append(top,instruction);
      if (i) {
        const label = el("label","workflow-pause");
        const pause = el("input");
        pause.type = "checkbox";
        pause.checked = Boolean(step.pause);
        pause.onchange = () => { step.pause = pause.checked; reset(); };
        label.append(pause,"开始本步前暂停，等待手动恢复");
        section.append(label);
      }
      list.append(section);
    });
  }
  add.onclick = () => {
    if (steps.length < 6) steps.push({ref:agents[0].deerflow_agent_name,instruction:""});
    renderSteps();
  };
  preview.onclick = () => {
    reset();
    try {
      const plan = workflowPlan(task.value,steps);
      $("workflow-files").append(workflowFile("脚本",plan.script),workflowFile("参数",JSON.stringify(plan.args,null,2)));
      $("workflow-export").hidden = false;
      $("workflow-export").scrollIntoView({block:"start"});
    } catch (e) { error.textContent = e.message; }
  };
  renderSteps();
}
