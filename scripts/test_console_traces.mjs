// Run with node --test scripts/test_console_traces.mjs. The console uses classic scripts.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const ui = vm.createContext({state:{agents:[]}});
for (const file of ["traces", "langfuse"]) {
  vm.runInContext(readFileSync(new URL("../console/"+file+".js", import.meta.url), "utf8"), ui);
}

function api(method, code, duration) {
  return ui.describeTrace({
    trace_id:"reference", duration_ms:duration,
    spans:[{kind:"api", status:code >= 400 ? "error" : "ok",
      detail:{method, status_code:code, path:"/platform/v1/agents"}}],
  });
}

test("default observation view respects tenant roles", () => {
  for (const role of ["owner","admin","member","metrics_scraper"]) {
    ui.state.identity = {provider:"feishu",role};
    assert.equal(ui.canReadLangfuse(), ["owner","admin"].includes(role));
  }
});

test("API rows have a readable operation, searchable reference, path and status", () => {
  const row = api("GET",401,0);
  assert.equal(row.label,"查询 Agent");
  assert.equal(row.target,"/platform/v1/agents");
  assert.equal(row.outcome,"error");
  assert.equal(row.result,"未认证");
  assert.match(row.search,/reference/);
  assert.match(row.search,/401/);
  assert.equal(ui.traceDuration(row.duration),"0 ms");
});

test("groups distinguish methods, retain zero times and count a failing trace once", () => {
  const rows = [api("GET",200,0),api("GET",502,100),api("POST",201,25)];
  const groups = ui.groupedTraces(rows);
  assert.equal(groups.length,2);
  assert.equal(groups[0].count,2);
  assert.equal(groups[0].failures,1);
  assert.equal(groups[0].duration,95);
  assert.equal(ui.traceP95([null,undefined]),null);
});

test("a multi-span run keeps its agent and never presents unknown as success", () => {
  const trace = {agent_name:"orders", error_count:0, trace_id:"a", spans:[
    {kind:"api",status:"ok",detail:{method:"POST",path:"/platform/v1/agents/orders/chat",status_code:200}},
    {kind:"run",status:"UNKNOWN"},{kind:"event",status:"ok"}]};
  const run = ui.describeTrace(trace);
  assert.equal(run.verb,"RUN");
  assert.equal(run.target,"orders");
  assert.equal(run.outcome,"unknown");
  assert.equal(run.code,null);
  trace.error_count=2;
  assert.equal(ui.groupedTraces([ui.describeTrace(trace)])[0].failures,1);
});

test("Langfuse and trace rows use Studio names without merging distinct agents", () => {
  ui.state.agents = ["channel-agent","support"].map(name => ({name,definition:{display_name:"渠道机器人"}}));
  ui.el = (tag, cls, textContent) => ({tag, textContent});
  for (const tag of ["b","h2"]) {
    const title = ui.langfuseAgentTitle(tag,"channel-agent");
    assert.equal(title.textContent,"渠道机器人");
    assert.equal(title.title,"channel-agent");
  }
  const rows = ui.state.agents.map(({name}) => ui.describeTrace({agent_name:name,spans:[{kind:"run"}]}));
  assert.equal(rows[0].target,"渠道机器人");
  assert.match(rows[0].search,/渠道机器人/);
  assert.match(rows[0].search,/channel-agent/);
  assert.equal(ui.groupedTraces(rows).length,2);
});

test("missing or blank Studio names fall back to the recorded agent", () => {
  ui.state.agents = [{name:"orders",definition:{display_name:" "}}];
  assert.equal(ui.observationAgentName("orders"),"orders");
  assert.equal(ui.observationAgentName("archived"),"archived");
  assert.equal(ui.observationAgentName(null),"DeerFlow");
});

test("private execution is searchable by harness, model and tool environment", () => {
  ui.harnessNames = {pi:"Pi Agent"};
  const row = ui.describeTrace({trace_id:"native",agent_name:"demo",spans:[
    {kind:"run",status:"succeeded",detail:{harness:"pi",model:"gpt-oss",sandbox:"seatbelt"}}]});
  assert.equal(row.runtime,"pi");
  assert.equal(row.label,"Pi Agent");
  assert.match(row.search,/seatbelt/);
  assert.match(row.search,/gpt-oss/);
  assert.equal(row.outcome,"ok");
});
