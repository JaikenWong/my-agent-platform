"use strict";

const usageView = { request: 0, axis: "agent", report: null };

function usageCost(row) {
  if (row.known_cost == null) return "未知";
  const amount = row.known_cost.toLocaleString("zh-CN", {maximumSignificantDigits: 10});
  return row.unknown_costs ? "已确认 " + amount + " · " + row.unknown_costs + " 条未知" : amount;
}

function renderUsage() {
  const {axis, report} = usageView;
  const box = $("usage-rows");
  const summary = $("usage-summary");
  const names = {agent:"Agent", model:"模型", harness:"框架"};
  $("usage-tabs").querySelectorAll("button").forEach(button => {
    button.setAttribute("aria-pressed", String(button.dataset.axis === axis));
    button.onclick = () => {
      usageView.axis = button.dataset.axis;
      renderUsage();
    };
  });
  const total = report.total;
  const period = "近 " + report.window_hours + " 小时";
  box.replaceChildren();
  if (!total.records) {
    summary.textContent = period + "暂无入账记录";
    return;
  }
  summary.textContent = period + " · " + total.tokens.toLocaleString() + " Token · " +
    total.records + " 条快照 · API 费用 " + usageCost(total);
  const table = el("table", "usage-table");
  const head = table.createTHead().insertRow();
  const fields = [names[axis], "Token 占比", "输入", "输出", "总 Token", "API 费用"];
  fields.forEach(label => head.appendChild(el("th", "", label)));
  const body = table.createTBody();
  for (const item of report.groups[axis]) {
    const row = body.insertRow();
    const label = row.insertCell();
    label.textContent = item.label;
    if (axis === "agent" && item.key && item.key !== item.label) label.append(el("small","hint",item.key));
    const ratio = total.tokens ? item.tokens / total.tokens : 0;
    const share = row.insertCell();
    const bar = el("span", "usage-bar");
    const fill = el("i");
    fill.style.width = ratio * 100 + "%";
    bar.append(fill);
    share.append(bar, ratio.toLocaleString("zh-CN", {style:"percent", maximumFractionDigits:1}));
    for (const value of [item.input_tokens, item.output_tokens, item.tokens, usageCost(item)]) {
      row.insertCell().textContent = value.toLocaleString();
    }
  }
  box.append(table);
}

async function loadUsage() {
  const request = ++usageView.request;
  try {
    const report = await api("GET", "/platform/v1/usage/breakdown");
    if (request !== usageView.request) return;
    usageView.report = report;
    renderUsage();
  } catch (error) {
    if (request !== usageView.request) return;
    $("usage-summary").textContent = "加载用量失败 · " + error.message;
    $("usage-rows").replaceChildren();
    $("usage-tabs").querySelectorAll("button").forEach(button => { button.onclick = null; });
  }
}
