// The runner can answer the fixed lab tool over stdio. No Docker access in the agent.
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

// Only the parent process has the model credential. It checks the actual
// framework context before forwarding any request to the provider.
export async function predict(context) {
  console.log(JSON.stringify({ predict: context }));
  return JSON.parse((await input.next()).value);
}
