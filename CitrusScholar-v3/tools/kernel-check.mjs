/**
 * Kernel check with an arbitrary prompt and expected pattern.
 *
 *   CITRUS_PROMPT="..." CITRUS_EXPECT="pandera" node tools/kernel-check.mjs
 */
import fs from "node:fs";
import { GatewayClient } from "../apps/desktop/dist-electron/auth.js";
import { Paths, SettingsStore } from "../apps/desktop/dist-electron/config.js";
import { PiKernel } from "../apps/desktop/dist-electron/pi/kernel.js";

const gateway = process.env.GATEWAY || "http://127.0.0.1:8083";
const dataDir = process.env.CITRUS_DATA_DIR || fs.mkdtempSync("/tmp/citrus-check-");
fs.mkdirSync(dataDir, { recursive: true });
const paths = new Paths();
const settings = new SettingsStore(paths.settingsFile);
const client = new GatewayClient(paths.data, gateway);
await client.login(process.env.CITRUS_USER || "demo", process.env.CITRUS_PASS || "");

const tools = [];
const errors = [];
let text = "";
const kernel = new PiKernel(paths, settings, client, (event) => {
  if (event.type === "delta") text += event.text ?? "";
  if (event.type === "tool_start") tools.push(event.tool);
  if (event.type === "error") errors.push(event.text);
  if (event.type === "status") console.log("status:", event.text);
});
const conversation = await kernel.create("check");
await kernel.prompt(conversation.id, process.env.CITRUS_PROMPT || "Say OK");
kernel.disposeAll();

const expect = process.env.CITRUS_EXPECT || "";
const hit = expect ? new RegExp(expect, "i").test(text) : true;
console.log("TOOLS:", [...new Set(tools)].join(","));
console.log("ERRORS:", errors.join(" | ") || "(none)");
console.log("ANSWER:", text.slice(0, 800));
console.log(hit && !errors.length ? "RESULT: PASS" : "RESULT: FAIL");
process.exit(hit && !errors.length ? 0 : 1);
