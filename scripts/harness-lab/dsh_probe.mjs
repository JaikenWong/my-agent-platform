// Load only the locally built agent core. No CLI profile, shell, files or model provider.
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";
import { lookup, predict, turns } from "./broker.mjs";

const entry = process.argv[2] + "/packages/core/agent-loop/lib/index.js";
const require = createRequire(entry);
const load = name => import(pathToFileURL(require.resolve("@deepseek-ai/" + name)));
const { Context } = await load("cordis");
const { LlmAdapter, createUserMessage, default: Llm } = await load("dsh-llm");
const { default: Sessions } = await load("dsh-session");
const { default: Prompt } = await load("dsh-system-prompt");
const { default: Tools, defineContentToolFixture } = await load("dsh-tools");
const { default: Registry } = await load("dsh-agent");
const { default: Loop } = await import(pathToFileURL(entry));

let turn;
const calls = [], lookups = [];
// DSH nests tool output inside a user-role tool-result block.
function textOf(message) {
  return message.content.map(block => {
    if (block.type === "text") return block.text;
    if (block.type === "tool-result" && !block.isError) return textOf(block);
    return "";
  }).join("");
}
class Fixture extends LlmAdapter {
  async resolveModel(provider, model) {
    return { provider, id: model, name: model };
  }
  async *stream({ messages, tools }) {
    if (calls.length >= 2) throw new Error("unexpected extra step");
    calls.push(messages.filter(m => m.role !== "system").map(textOf).filter(Boolean));
    const step = turn.predict ? await predict(calls.at(-1)) : (calls.length === 1 ? turn : { response: turn.response });
    const lookup = step.lookup;
    if (lookup && !tools.some(t => t.name === "lab_lookup")) throw new Error("tool missing");
    const block = lookup
      ? { type: "tool-call", name: "lab_lookup", id: "order1", arguments: JSON.stringify({ code: lookup }) }
      : { type: "text", text: step.response };
    yield { type: "block-start", index: 0, blockType: block.type };
    if (!lookup) yield { type: "text-delta", index: 0, text: block.text };
    yield { type: "block-end", index: 0, block };
    yield { type: "finish", reason: { kind: lookup ? "tool-calls" : "stop" } };
  }
}

const ctx = new Context();
for (const plugin of [Llm, Sessions, Prompt, Tools, Registry]) await ctx.plugin(plugin);
await ctx.plugin(Loop, { agents: [] });
ctx.llm.registerAdapter(["fixture"], new Fixture());
ctx.tools.register(defineContentToolFixture({
  name: "lab_lookup", description: "Return a synthetic order status.",
  parameters: { code: { type: "string", required: true } },
  async execute({ code }) {
    lookups.push(code);
    return [{ type: "text", text: await lookup(code) }];
  },
}));
const agents = new Map();
for (turn of await turns()) {
  calls.length = lookups.length = 0;
  if (!agents.has(turn.thread)) {
    agents.set(turn.thread, await ctx.agentLoop.create(turn.thread, { provider: "fixture", model: "fixture" }));
  }
  const agent = agents.get(turn.thread);
  const start = agent.session.events.length;
  agent.followup(createUserMessage({ content: [{ type: "text", text: turn.message }], source: { kind: "user" } }));
  await agent.whenIdle();
  const last = agent.session.events.slice(start).findLast(e => e.type === "assistant/message");
  console.log(JSON.stringify({ reply: last && textOf(last.data.message), calls, lookups }));
}
