// One process per turn. Only the Python worker can talk to a provider or sandbox.
import {createRequire} from "node:module";
import {pathToFileURL} from "node:url";
import {createInterface} from "node:readline";

const [, , harness, root] = process.argv;
const input = createInterface({input:process.stdin})[Symbol.asyncIterator]();
const read = async () => JSON.parse((await input.next()).value);
const {message,model,enabled} = await read();
const name = "text_stats";
const description = "Count characters, lines and UTF-8 bytes in the latest user message.";
async function request(event) {
  console.log(JSON.stringify(event));
  return read();
}
async function stats() {
  return [{type:"text",text:await request({kind:"tool"})}];
}

async function dsh() {
  const entry = root+"/packages/core/agent-loop/lib/index.js";
  const require = createRequire(entry);
  const load = name => import(pathToFileURL(require.resolve("@deepseek-ai/"+name)));
  const {Context} = await load("cordis");
  const {LlmAdapter,createUserMessage,default:Llm} = await load("dsh-llm");
  const {default:Sessions} = await load("dsh-session");
  const {default:Prompt} = await load("dsh-system-prompt");
  const {default:Tools,defineContentToolFixture} = await load("dsh-tools");
  const {default:Registry} = await load("dsh-agent");
  const {default:Loop} = await import(pathToFileURL(entry));
  class Provider extends LlmAdapter {
    async resolveModel(provider,id) { return {provider,id,name:id}; }
    async *stream({messages,tools}) {
      if (enabled && !tools.some(t=>t.name===name)) throw Error("tool unavailable");
      const result = messages.at(-1).content.find(b=>b.type==="tool-result");
      const step = await request({kind:"model",result:result?.content[0]?.text});
      const block = step.tool ? {type:"tool-call",id:"stats1",name,arguments:"{}"} : {type:"text",text:step.text};
      yield {type:"block-start",index:0,blockType:block.type};
      if (!step.tool) yield {type:"text-delta",index:0,text:step.text};
      yield {type:"block-end",index:0,block};
      yield {type:"finish",reason:{kind:step.tool?"tool-calls":"stop"}};
    }
  }
  const ctx = new Context();
  for (const plugin of [Llm,Sessions,Prompt,Tools,Registry]) await ctx.plugin(plugin);
  await ctx.plugin(Loop,{agents:[]});
  ctx.llm.registerAdapter(["platform"],new Provider());
  if (enabled) ctx.tools.register(defineContentToolFixture({name,description,parameters:{},execute:stats}));
  const agent = await ctx.agentLoop.create("turn",{provider:"platform",model});
  agent.followup(createUserMessage({content:[{type:"text",text:message}],source:{kind:"user"}}));
  await agent.whenIdle();
  const last = agent.session.events.findLast(e=>e.type==="assistant/message");
  return last?.data.message.content.map(b=>b.text??"").join("");
}

async function pi() {
  const load = name => import(pathToFileURL(root+"/"+name+"/dist/index.js"));
  const {Agent} = await load("pi-agent-core");
  const {createAssistantMessageEventStream} = await load("pi-ai");
  const tool = {name,label:"Text stats",description,parameters:{type:"object",properties:{}},
    async execute() {return {content:await stats(),details:{}};}};
  const pricing = {input:0,output:0,cacheRead:0,cacheWrite:0};
  const profile = {id:model,name:model,api:"platform",provider:"platform",baseUrl:"",reasoning:false,
    input:["text"],cost:pricing,contextWindow:65536,maxTokens:2048};
  async function streamFn(_,context) {
    const last = context.messages.at(-1);
    const result = last.role==="toolResult" ? last.content[0]?.text : undefined;
    const step = await request({kind:"model",result});
    const content = step.tool ? {type:"toolCall",id:"stats1",name,arguments:{}} : {type:"text",text:step.text};
    const reply = {role:"assistant",content:[content],api:"platform",provider:"platform",model,
      usage:{input:step.input,output:step.output,cacheRead:0,cacheWrite:0,totalTokens:step.input+step.output,
        cost:{...pricing,total:0}},stopReason:step.tool?"toolUse":"stop",timestamp:Date.now()};
    const stream = createAssistantMessageEventStream();
    stream.push({type:"done",reason:reply.stopReason,message:reply});
    stream.end();
    return stream;
  }
  const agent = new Agent({initialState:{model:profile,tools:enabled?[tool]:[]},streamFn});
  await agent.prompt(message);
  if (agent.state.errorMessage) throw Error("Pi failed");
  return agent.state.messages.at(-1).content.map(b=>b.text??"").join("");
}

const reply = await ({pi,dsh})[harness]();
console.log(JSON.stringify({kind:"done",reply}));
