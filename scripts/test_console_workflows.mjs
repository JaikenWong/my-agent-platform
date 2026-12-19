import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const ui = vm.createContext({});
vm.runInContext(readFileSync(new URL("../console/workflows.js",import.meta.url),"utf8"),ui);
const steps = [{ref:"lead_agent",instruction:"收集依据"},{ref:"reviewer",instruction:"核对证据",pause:true}];

test("workflows separate data from instructions and code", () => {
  const task = '";throw new Error("only data");';
  const plan = ui.workflowPlan(task, steps);
  assert.equal(plan.args.task, task);
  assert.ok(!plan.script.includes(task));
  assert.ok(!plan.script.includes("核对证据"));
  assert.match(plan.script,/previous:step1.output/);
  assert.match(plan.script,/await pause/);
});

test("workflow validation rejects unsupported refs, lengths and incomplete steps", () => {
  for (const invalid of [steps.slice(0,1), Array(7).fill(steps[0]),
    [steps[0],{ref:'";',instruction:"b"}],[steps[0],{ref:"b",instruction:" "}]]) {
    assert.throws(() => ui.workflowPlan("sample",invalid));
  }
  assert.throws(() => ui.workflowPlan(" ",steps));
});
