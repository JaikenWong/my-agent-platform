import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const ui = vm.createContext({});
vm.runInContext(readFileSync(new URL("../console/versions.js",import.meta.url),"utf8"),ui);

test("version comparison preserves arrays, removes key-order noise and tracks unsets",()=>{
  const active = {model:{ref:"local",options:{a:true,b:false}},mcp:{installations:[]}};
  const before = {model:{options:{b:false,a:true},ref:"local"},mcp:null,confirmation:{}};
  assert.deepEqual(Array.from(ui.releaseChanges(active,before)),["mcp","confirmation"]);
  assert.equal(ui.releaseChanges(active,active).length,0);
});
