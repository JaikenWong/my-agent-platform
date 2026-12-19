// Run with node --test scripts/test_console_traces.mjs. The console uses classic scripts.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const ui = vm.createContext({state:{}});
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
