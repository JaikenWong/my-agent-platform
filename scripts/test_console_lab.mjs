import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const ui = vm.createContext({harnessNames:{dsh:"DSH",pi:"Pi",deerflow:"DeerFlow"},
  sandboxNames:{local:"host",seatbelt:"Seatbelt",docker:"Docker"}});
for (const file of ["lab","lab-jobs"]) {
  vm.runInContext(readFileSync(new URL("../console/"+file+".js",import.meta.url),"utf8"),ui);
}
const read = name=>JSON.parse(readFileSync(new URL("../console/lab-"+name+".json",import.meta.url),"utf8"));

test("legacy paid reports have unknown first text, sandbox start and cache data",()=>{
  const report = ui.validateTrials(read("model"));
  assert.equal(report.model,"deepseek-flash");
  for (const k of ["first_text_ms","cached_tokens","sandbox_ms"]) assert.equal(ui.medianMetric(report.trials,k),null);
  assert.throws(()=>ui.validateTrials({...report,billing:"local"}));
});

test("local snapshot contains comparable repeated exercises",()=>{
  const report = ui.validateTrials(read("local"));
  assert.equal(report.billing,"local");
  const groups = new Map();
  for (const r of report.trials) {
    const key = [r.harness,r.sandbox,r.case].join("/");
    groups.set(key,1+(groups.get(key)||0));
    if (r.passed) {
      assert.ok(r.first_text_ms<=r.elapsed_ms);
      assert.equal(typeof r.answer,"string");
      if (r.tool_calls) assert.ok(r.sandbox_ms<=r.tool_ms);
      else assert.equal(r.lookup,null);
    }
  }
  assert.equal(groups.size,36);
  assert.ok([...groups.values()].every(n=>n>=2));
});

test("only explicitly available local models are offered",()=>{
  const targets={harnesses:["pi"],sandboxes:["docker"]};
  const plan={...targets,model:"gpt-oss-20b"};
  assert.match(ui.unsupportedPlan(plan,targets),/未连接/);
  assert.equal(ui.unsupportedPlan(plan,{...targets,local_model:plan.model}),"");
});
