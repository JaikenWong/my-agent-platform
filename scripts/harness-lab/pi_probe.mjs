// Use the installed Pi Agent core with the SDK's in-memory model provider.
import { lookup, predict, turns } from "./broker.mjs";
import { pathToFileURL } from "node:url";

const load = name => import(pathToFileURL(process.argv[2] + "/" + name + "/dist/index.js"));
const { Agent } = await load("pi-agent-core");
const { getCurrentTools, createFauxCore, fauxAssistantMessage, fauxToolCall } = await load("pi-ai");
const model = createFauxCore({});
const lookups = [];
const tool = {
  name: "lab_lookup", label: "Lookup", description: "Return a synthetic order status.",
  parameters: { type: "object", properties: { code: { type: "string" } }, required: ["code"] },
  async execute(id, { code }) {
    lookups.push(code);
    return { content: [{ type: "text", text: await lookup(code) }], details: {} };
  },
};

function textOf({ content }) {
  return typeof content === "string" ? content : content.map(b => b.text ?? "").join("");
}

const agents = new Map();
for (const turn of await turns()) {
  const calls = [];
  lookups.length = 0;
  async function respond({ messages, tools }) {
    calls.push(messages.filter(m => m.role !== "system").map(textOf).filter(Boolean));
    if (turn.predict && !(tools ?? getCurrentTools(messages)).some(t => t.name === tool.name)) {
      throw new Error("tool missing");
    }
    const step = turn.predict ? await predict(calls.at(-1)) : (calls.length === 1 ? turn : { response: turn.response });
    if (step.lookup) {
      return fauxAssistantMessage(fauxToolCall(tool.name, { code: step.lookup }), { stopReason: "toolUse" });
    }
    return fauxAssistantMessage(step.response);
  }
  model.setResponses(turn.lookup || turn.predict ? [respond, respond] : [respond]);
  if (!agents.has(turn.thread)) {
    agents.set(turn.thread, new Agent({
      initialState: { model: model.getModel(), tools: [tool] },
      streamFn: model.streamSimple,
    }));
  }
  const agent = agents.get(turn.thread);
  await agent.prompt(turn.message);
  if (agent.state.errorMessage) throw new Error(agent.state.errorMessage);
  console.log(JSON.stringify({ reply: textOf(agent.state.messages.at(-1)), calls, lookups }));
}
