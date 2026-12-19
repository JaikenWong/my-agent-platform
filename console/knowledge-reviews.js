"use strict";

const reviewPath = "/platform/v1/catalog/knowledge-reviews";
const reviewAccess = {private:"仅自己", read:"团队只读", replay:"团队可复跑"};
let reviewListRequest = 0;
let reviewDetailRequest = 0;
let reviewOffset = 0;

function reviewButton(label, action, style = "") {
  const button = el("button", "btn sm " + style, label);
  button.onclick = async () => {
    button.disabled = true;
    const error = $("review-error");
    error.textContent = "";
    try {
      await action();
    } catch (e) {
      if ($("review-dialog").open) error.textContent = e.message;
      else toast(e.message, true);
    } finally {
      button.disabled = false;
    }
  };
  return button;
}

async function loadReviews(offset = 0) {
  const request = ++reviewListRequest;
  const list = $("reviews-list");
  $("reviews-refresh").onclick = () => loadReviews(reviewOffset);
  $("reviews-new").hidden = state.identity?.role === "member";
  $("reviews-new").onclick = () => reviewEditor();
  $("review-close").onclick = () => $("review-dialog").close();
  $("review-dialog").onclose = () => {
    ++reviewDetailRequest;
    $("review-body").replaceChildren();
    $("review-error").textContent = "";
  };
  try {
    const {items,more} = await api("GET", reviewPath + "?offset=" + offset);
    if (request !== reviewListRequest) return;
    if (!items.length && offset) return loadReviews(Math.max(0,offset-20));
    reviewOffset = offset;
    list.replaceChildren();
    if (!items.length) list.append(el("p","hint","暂无评测。新建时可载入差旅报销示例。"));
    for (const item of items) {
      const row = el("div", "review-row");
      row.append(el("span", "badge " + (item.passed ? "ok" : "warn"), item.passed ? "通过" : "待核对"),
        el("strong","",item.question), el("span","hint",(item.owned ? "我的 · " : "") + reviewAccess[item.access]),
        reviewButton("查看", () => openReview(item.id)));
      list.append(row);
    }
    if (offset) list.append(reviewButton("上一页", () => loadReviews(offset-20)));
    if (more) list.append(reviewButton("下一页", () => loadReviews(offset+20)));
  } catch (e) {
    if (request === reviewListRequest) list.replaceChildren(el("p","hint","评测列表加载失败 · " + e.message));
  }
}

function reviewDialog(title) {
  $("review-title").textContent = title;
  $("review-error").textContent = "";
  const dialog = $("review-dialog");
  const body = $("review-body");
  body.replaceChildren();
  if (!dialog.open) dialog.showModal();
  dialog.scrollTop = 0;
  return body;
}

function reviewEditor() {
  const generation = ++reviewDetailRequest;
  const box = reviewDialog("新建引用评测");
  const note = el("p","hint","仅保存到当前租户，默认仅自己可见。请使用获准保存的材料。");
  const fields = {};
  function field(key,title,rows,placeholder) {
    const label = el("label","field");
    const input = el("textarea");
    input.rows = rows;
    input.placeholder = placeholder;
    fields[key] = input;
    label.append(el("span","",title),input);
    return label;
  }
  box.append(note,reviewButton("载入差旅报销示例",async () => {
    const response = await fetch("/knowledge-example.json");
    if (!response.ok) throw new Error("无法加载示例文件。");
    const sample = await response.json();
    if (generation !== reviewDetailRequest) return;
    if (Object.values(fields).some(f=>f.value) && !confirm("用合成示例替换当前草稿？")) return;
    fields.question.value = sample.question;
    fields.answer.value = sample.answer;
    fields.terms.value = sample.terms.join("\n");
    fields.sources.value = JSON.stringify(sample.sources,null,2);
  }),field("question","问题",2,"输入团队成员的问题"),
    field("answer","回答 · 保留原始 Markdown 引用",4,"在此粘贴带来源链接的回答"),
    field("terms","必需关键词 · 每行一个，可留空",2,"例如报销期限、附件名称"),
    field("sources","证据列表 · JSON 数组",6,'每条含 id、title、excerpt、required。载入示例可查看格式。'));
  box.append(reviewButton("保存并评测",async () => {
    let sources;
    try { sources = JSON.parse(fields.sources.value); }
    catch { throw new Error("证据列表不是有效的 JSON 数组，请检查括号和引号。"); }
    const row = await api("POST", reviewPath, {
      question:fields.question.value, answer:fields.answer.value, sources,
      terms:fields.terms.value.split("\n").map(s=>s.trim()).filter(Boolean),
    });
    loadReviews();
    if (generation === reviewDetailRequest) showReview(row);
  },"primary"));
}

function reviewSummary(result) {
  const items = [
    "来源匹配 " + result.matched + "/" + result.cited,
    "必引覆盖 " + result.covered + "/" + result.required,
  ];
  if (result.invalid) items.push("格式异常 " + result.invalid);
  if (result.unknown.length) items.push("未提供证据 " + result.unknown.join("、"));
  if (result.missing_terms.length) items.push("缺少关键词 " + result.missing_terms.join("、"));
  return items.join(" · ");
}

async function openReview(id) {
  const request = ++reviewDetailRequest;
  const row = await api("GET",reviewPath+"/"+id);
  if (request === reviewDetailRequest) showReview(row);
}

function reviewParts(answer, sources) {
  const links = /\[(?:\\.|[^\[\]\\\n])+\]\(#(?:user-content-)?knowledge-(source-[a-f0-9]{32}|[a-f0-9]{32}-[1-9][0-9]{0,2})\)/g;
  const parts = [];
  let cursor = 0;
  for (const match of answer.matchAll(links)) {
    parts.push(answer.slice(cursor,match.index));
    const id = match[1].replace(/^source-/,"");
    const source = sources.find(s => s.id === id);
    parts.push(source || {title:"未知来源",id:null});
    cursor = match.index + match[0].length;
  }
  parts.push(answer.slice(cursor));
  return parts;
}

function showReview(row) {
  const request = ++reviewDetailRequest;
  const box = reviewDialog("引用评测 · " + reviewAccess[row.access]);
  const {sample,result} = row;
  const path = reviewPath + "/" + row.id;
  const summary = el("div","review-score");
  summary.append(el("span","badge " + (result.passed ? "ok" : "warn"), result.passed ? "通过" : "待核对"),
    el("span","",reviewSummary(result)));
  const answer = el("p","review-answer");
  const evidence = new Map();
  for (const part of reviewParts(sample.answer,sample.sources)) {
    if (typeof part === "string") answer.append(part);
    else if (!part.id) answer.append(el("span","badge warn",part.title));
    else {
      const link = el("button","review-link",part.title);
      link.onclick = () => {
        const source = evidence.get(part.id);
        source.open = true;
        source.querySelector("summary").focus({preventScroll:true});
        source.scrollIntoView({block:"nearest"});
      };
      answer.append(link);
    }
  }
  box.append(el("h3","",sample.question),summary,answer);
  if (sample.terms.length) box.append(el("p","hint","必需关键词 · " + sample.terms.join("、")));
  for (const source of sample.sources) {
    const details = el("details","review-source");
    const missing = result.missing.includes(source.id);
    const label = missing ? "漏引" : source.required ? "已引用" : "可选";
    details.append(el("summary",missing ? "missing" : "",label + " · " + source.title),
      el("p","review-answer",source.excerpt),el("small","hint",source.id));
    details.open = missing;
    evidence.set(source.id,details);
    box.append(details);
  }
  const actions = el("div","review-actions");
  async function update(method,suffix,data) {
    try { return await api(method,path+suffix,data); }
    catch (e) {
      if (request === reviewDetailRequest) {
        box.replaceChildren(el("p","hint","请关闭并刷新列表后再试。"));
        loadReviews(reviewOffset);
      }
      throw e;
    }
  }
  if (row.owned || row.access === "replay") {
    actions.append(reviewButton("复跑评测",async () => {
      const fresh = await update("POST","/replay");
      if (request === reviewDetailRequest) {
        showReview({...row,result:fresh});
        $("review-body").prepend(el("p","hint","已基于原始快照复跑，保留首次评测记录。"));
      }
    },"primary"));
  }
  if (row.owned) {
    box.append(el("p","hint","分享后本租户成员可查看完整问答和证据。撤销仅阻止后续访问，无法收回已查看的副本。"));
    for (const [access,label] of Object.entries(reviewAccess)) {
      if (access === row.access) continue;
      actions.append(reviewButton(access === "private" ? "撤销分享" : label,async () => {
        if (access !== "private" && !confirm("确认将这份问答及全部证据设为「" + label + "」？")) return;
        const changed = await update("PUT","/sharing",{access,revision:row.revision});
        if (request === reviewDetailRequest) showReview(changed);
        loadReviews(reviewOffset);
      }));
    }
    actions.append(reviewButton("删除",async () => {
      if (!confirm("永久删除此评测及分享？")) return;
      await update("DELETE","?revision="+row.revision);
      if (request === reviewDetailRequest) $("review-dialog").close();
      loadReviews(reviewOffset);
    },"danger"));
  }
  box.append(actions);
}
