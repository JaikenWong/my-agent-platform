import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const ui = vm.createContext({});
vm.runInContext(readFileSync(new URL("../console/usage.js",import.meta.url),"utf8"),ui);

test("unknown and partial bills stay distinct from local inference", () => {
  assert.equal(ui.usageCost({known_cost:null,unknown_costs:2}), "未知");
  assert.equal(ui.usageCost({known_cost:0,unknown_costs:0}), "0");
  assert.equal(ui.usageCost({known_cost:0,unknown_costs:7}), "已确认 0 · 7 条未知");
  assert.equal(ui.usageCost({known_cost:0.00000002,unknown_costs:0}), "0.00000002");
});
