// The runner can answer the one fixed lab tool over stdio. No Docker access in the agent.
import { readFileSync } from "node:fs";
import { createInterface } from "node:readline";
const input = process.argv.includes("--broker")
  ? createInterface({ input: process.stdin })[Symbol.asyncIterator]() : null;

export async function turns() {
  return JSON.parse(input ? (await input.next()).value : readFileSync(0, "utf8"));
}

export async function lookup(code) {
  if (!input) return code + "/已发货";
  console.log(JSON.stringify({ lookup: code }));
  return JSON.parse((await input.next()).value);
}
