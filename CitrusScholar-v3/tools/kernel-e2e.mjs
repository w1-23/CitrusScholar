/**
 * Headless end-to-end check of the desktop Pi kernel against a live gateway.
 *
 *   CITRUS_DATA_DIR=/tmp/citrus-e2e GATEWAY=http://127.0.0.1:8083 \
 *   CITRUS_USER=demo CITRUS_PASS=... node tools/kernel-e2e.mjs
 *
 * It creates a real Pi session, asks a question that requires knowledge_search,
 * and fails unless the answer carries citations resolved from the gateway.
 */
import fs from "node:fs";
import path from "node:path";
import { GatewayClient } from "../apps/desktop/dist-electron/auth.js";
import { SettingsStore } from "../apps/desktop/dist-electron/config.js";
import { PiKernel } from "../apps/desktop/dist-electron/pi/kernel.js";

const gateway = process.env.GATEWAY || "http://127.0.0.1:8083";
const user = process.env.CITRUS_USER || "demo";
const pass = process.env.CITRUS_PASS || "";
const dataDir = process.env.CITRUS_DATA_DIR || fs.mkdtempSync("/tmp/citrus-e2e-");
const prompt =
  process.env.CITRUS_PROMPT ||
  "请用 knowledge_search 检索柑橘溃疡病抗性机制，再用两三句话总结，句末用 [1][2] 这样的编号标注引用。只写编号，不要输出任何内部 ID 或来源对照表。";

fs.mkdirSync(dataDir, { recursive: true });
const { Paths } = await import("../apps/desktop/dist-electron/config.js");
const paths = new Paths();
const settings = new SettingsStore(paths.settingsFile);
const client = new GatewayClient(paths.data, settings.read().gatewayUrl || gateway);
settings.write({ gatewayUrl: gateway });

await client.login(user, pass);
const events = [];
let citations = 0;
const kernel = new PiKernel(paths, settings, client, (event) => {
  events.push(event);
  if (event.type === "tool_end") {
    const list = event.detail?.result?.details?.citations;
    if (Array.isArray(list)) citations += list.length;
  }
  if (event.type === "done") process.stdout.write("\n[done]\n");
});

const conversation = await kernel.create("E2E");
console.log(`conversation ${conversation.id} cwd ${conversation.cwd}`);
await kernel.prompt(conversation.id, prompt);

const answer = events
  .filter((event) => event.type === "delta")
  .map((event) => event.text)
  .join("");
const tools = events.filter((event) => event.type === "tool_start").map((event) => event.tool);
const errors = events.filter((event) => event.type === "error").map((event) => event.text);
const usage = kernel.usage(conversation.id);

console.log("TOOLS:", [...new Set(tools)].join(",") || "(none)");
console.log("ERRORS:", errors.join(" | ") || "(none)");
console.log("CITATIONS:", citations);
console.log("USAGE:", JSON.stringify(usage));
console.log("ANSWER:\n" + answer.slice(0, 1200));

kernel.disposeAll();

const leaked = /cite_[0-9a-f]{6,}|doc_[0-9a-f]{6,}|chk_[0-9a-f]{6,}/.test(answer);
const ok = answer.trim().length > 40 && citations > 0 && errors.length === 0 && tools.includes("knowledge_search") && !leaked;
if (leaked) console.log("LEAKED INTERNAL IDS IN ANSWER");
console.log(ok ? "\nRESULT: PASS" : "\nRESULT: FAIL");
process.exit(ok ? 0 : 1);
