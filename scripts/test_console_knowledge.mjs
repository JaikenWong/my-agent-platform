import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const ui = vm.createContext({});
vm.runInContext(readFileSync(new URL("../console/knowledge-reviews.js",import.meta.url),"utf8"),ui);

test("citation review distinguishes missing evidence, malformed links and absent keywords", () => {
  const text = ui.reviewSummary({matched:1,cited:2,required:3,covered:1,invalid:2,unknown:["unseen"],missing_terms:["票据"]});
  assert.equal(text, "来源匹配 1/2 · 必引覆盖 1/3 · 格式异常 2 · 未提供证据 unseen · 缺少关键词 票据");
});
