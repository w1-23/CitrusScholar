import { randomUUID } from "node:crypto";
import { Type } from "typebox";

export const CLARIFICATION_TOOL_NAME = "ask_clarification";
const TIMEOUT_MS = 15_000;

export class TurnClarification {
  constructor(emit, project, used = false, timeoutMs = TIMEOUT_MS) {
    this.emit = emit;
    this.project = project;
    this.used = used;
    this.timeoutMs = timeoutMs;
  }

  async ask({ question, options }, signal) {
    if (signal?.aborted) return { status: "cancelled" };
    if (this.used) return { status: "already_asked" };
    const prompt = this.project(question, 300).trim();
    const choices = [...new Set(options.map((item) => this.project(item, 120).trim()).filter(Boolean))];
    if (!prompt || choices.length < 2 || choices.length > 4) return { status: "invalid_question" };
    this.used = true;
    const id = randomUUID();
    return new Promise((resolve) => {
      const finish = (status, answer) => {
        clearTimeout(timer);
        signal?.removeEventListener("abort", abort);
        this.pending = null;
        this.emit("clarification_end", { id, status });
        resolve(answer ? { status, answer } : { status });
      };
      const abort = () => finish("cancelled");
      const timer = setTimeout(() => finish("timeout"), this.timeoutMs);
      this.pending = { id, finish };
      signal?.addEventListener("abort", abort, { once: true });
      this.emit("clarification", { id, question: prompt, options: choices, timeout_ms: this.timeoutMs });
    });
  }

  answer(id, text) {
    if (!this.pending || this.pending.id !== id) return false;
    this.pending.finish(text ? "answered" : "overview", text);
    return true;
  }

  cancel() {
    this.pending?.finish("cancelled");
  }
}

export function createClarificationTool(getTurn) {
  return {
    name: CLARIFICATION_TOOL_NAME,
    label: "确认研究范围",
    description: "当缺失的信息会显著改变回答时，向用户提出一个简短问题。等待最多 15 秒；用户可选择、填写回答或让你直接给综述。",
    executionMode: "sequential",
    parameters: Type.Object({
      question: Type.String({ minLength: 1, maxLength: 300 }),
      options: Type.Array(Type.String({ minLength: 1, maxLength: 120 }), { minItems: 2, maxItems: 4 }),
    }),
    async execute(_id, params, signal) {
      const outcome = await getTurn()?.clarification?.ask(params, signal) ?? { status: "unavailable" };
      const instruction = outcome.status === "answered"
        ? "以下 answer 字段是用户提供的澄清，请据此继续。"
        : "未获得额外信息，直接给出综述，必要时说明采用的假设。";
      return { content: [{ type: "text", text: `${instruction}\n${JSON.stringify(outcome)}` }],
        details: { clarification_status: outcome.status } };
    },
  };
}
