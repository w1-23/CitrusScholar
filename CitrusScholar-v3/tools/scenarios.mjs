/**
 * Real scenario runs through the desktop Pi kernel.
 *
 *   node tools/scenarios.mjs data-audit|figure|refs|integrity [--keep]
 *
 * Creates a conversation workspace, drops in fixtures, asks the agent to do the
 * task, then inspects what was actually produced (files, tool calls, citation of
 * academic sources). Nothing is mocked: the model is OpenCode Go and the skills
 * are the bundled ones.
 */
import fs from "node:fs";
import path from "node:path";
import { GatewayClient } from "../apps/desktop/dist-electron/auth.js";
import { Paths, SettingsStore } from "../apps/desktop/dist-electron/config.js";
import { PiKernel } from "../apps/desktop/dist-electron/pi/kernel.js";

const scenario = process.argv[2] ?? "data-audit";
const gateway = process.env.GATEWAY || "http://127.0.0.1:8083";
const dataDir = process.env.CITRUS_DATA_DIR || `/tmp/citrus-scenario-${scenario}`;
fs.mkdirSync(dataDir, { recursive: true });

const CSV = `tree_id,treatment,yield_kg,fruit_count,note
T01,control,42.1,310,
T02,control,39.8,,healthy
T03,control,41.2,298,
T04,treated,58.4,455,
T05,treated,61.0,470,
T05,treated,61.0,470,duplicate row
T07,treated,-3.2,120,instrument error
T08,treated,999.0,88,unit mistake
T09,treated,57.6,449,
T10,control,40.5,305,
`;

const REFS = `1. Kucsko G, Maurer PC, Yao NY, et al. Nanometre-scale thermometry in a living cell. Nature. 2013. doi:10.1038/nature12373
2. Zhang Y, et al. Citrus canker resistance mechanisms in sweet orange. Nature Plants. 2019. doi:10.1038/s41477-019-0001-9
3. Li X, et al. A fabricated study of citrus greening quantum control. Journal of Imaginary Citrus. 2024. doi:10.9999/fake.2024.001
`;

const PROMPTS = {
  "data-audit": `请审查当前工作目录 inputs/ 下的 citrus_yield.csv。要求：1) 用 pandera 写可复现规则并运行；2) 报告缺失值、重复样本、异常值与单位错误，精确到行；3) 把审查报告写到 outputs/audit_report.md，把规则脚本写到 outputs/audit_rules.py；4) 用一两句话总结最严重的问题。`,
  figure: `请用 inputs/citrus_yield.csv 画一张 Nature 风格的图：按 treatment 分组展示 yield_kg（点 + 误差棒），标注样本量，配色简洁；输出 outputs/figure.svg、outputs/figure.png 和 outputs/figure.pdf 三个文件，并在回答里说明图中统计口径。`,
  refs: `请核验 inputs/refs.txt 里的三条参考文献：逐条用 Crossref 或 OpenAlex 核对题名、年份、DOI 是否真实一致，输出「一致 / 近似 / 不一致」并给出证据；把核验结果写到 outputs/reference_report.md。禁止编造。`,
  integrity: `请检查 inputs/refs.txt 第 3 条与 inputs/citrus_yield.csv 的一致性风险：指出可能的数据异常与不可核验的文献，给出证据位置与合规处理建议，把结论写到 outputs/integrity_report.md。`,
};

// The desktop app prepends the research runtime to PATH; mirror that here so the
// agent's bash tool can import pandas/pandera.
const runtimeBin = path.resolve(".runtime/python/bin");
if (fs.existsSync(path.join(runtimeBin, "python"))) {
  process.env.PATH = `${runtimeBin}${path.delimiter}${process.env.PATH ?? ""}`;
  process.env.CITRUS_PYTHON = path.join(runtimeBin, "python");
}

const paths = new Paths();
const settings = new SettingsStore(paths.settingsFile);
const client = new GatewayClient(paths.data, gateway);
await client.login(process.env.CITRUS_USER || "demo", process.env.CITRUS_PASS || "");

const tools = [];
const errors = [];
const statuses = [];
let text = "";
const kernel = new PiKernel(paths, settings, client, (event) => {
  if (event.type === "delta") text += event.text ?? "";
  if (event.type === "tool_start") tools.push(event.tool);
  if (event.type === "tool_end" && event.detail?.ok === false) errors.push(`tool failed: ${event.tool}`);
  if (event.type === "status") statuses.push(event.text);
  if (event.type === "error") errors.push(event.text);
});

const conversation = await kernel.create(`scenario-${scenario}`);
const inputs = path.join(conversation.cwd, "inputs");
fs.mkdirSync(inputs, { recursive: true });
if (scenario === "refs" || scenario === "integrity") fs.writeFileSync(path.join(inputs, "refs.txt"), REFS);
else fs.writeFileSync(path.join(inputs, "citrus_yield.csv"), CSV);

const started = Date.now();
await kernel.prompt(conversation.id, PROMPTS[scenario] ?? "请说明你能做什么。");
kernel.disposeAll();

const outDir = path.join(conversation.cwd, "outputs");
const produced = fs.existsSync(outDir)
  ? fs.readdirSync(outDir).map((name) => ({ name, bytes: fs.statSync(path.join(outDir, name)).size }))
  : [];
const blockedCall = statuses.length > 0;
const ok = produced.length > 0 && text.trim().length > 80 && !blockedCall;
const report = {
  scenario,
  result: ok ? "pass" : "check",
  retries: errors.length,
  at: new Date().toISOString(),
  seconds: Math.round((Date.now() - started) / 1000),
  tools: [...new Set(tools)],
  tool_failures: errors,
  blocked: statuses,
  produced,
  answer: text.slice(0, 2500),
  cwd: conversation.cwd,
};
const dir = path.resolve(".runtime/acceptance");
fs.mkdirSync(dir, { recursive: true });
const stamp = new Date().toISOString().replace(/[:.]/g, "-");
fs.writeFileSync(path.join(dir, `scenario-${scenario}-${stamp}.json`), JSON.stringify(report, null, 2));

console.log(`SCENARIO: ${scenario} (${report.seconds}s)`);
console.log("TOOLS:", report.tools.join(",") || "(none)");
console.log("FAILURES:", report.tool_failures.join(" | ") || "(none)");
console.log("ARTIFACTS:", produced.map((f) => `${f.name}:${f.bytes}`).join(",") || "(none)");
console.log("ANSWER:\n" + report.answer);
console.log(ok ? "\nRESULT: PASS" : "\nRESULT: CHECK");
process.exit(ok ? 0 : 2);
