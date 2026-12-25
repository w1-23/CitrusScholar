import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, test } from "node:test";

import { finalizeAnswer } from "../src/final-answer.mjs";

const work = await mkdtemp(join(tmpdir(), "citrus-answer-test-"));
process.env.CITRUSWEB_RUNTIME = work;
process.env.CITRUSWEB_RUNTIME_ENV = join(work, "missing.env");
const { QaRuntime } = await import("../src/session.mjs");
after(() => rm(work, { recursive: true, force: true }));

const clean = "- **修正后的机构** [4]\n   - 已核对的作者和 DOI [9]";
const draft = "- 初拟为某研究组…更正：**修正后的机构** [4]\n   - 尚未核实的人名? 更正：已核对的作者和 DOI [9]";
const confirm = rows => rows.map(({ id, removal }) => ({ id, remove: removal }));

test("only deletes confirmed provisional prose from the two reported formats", async () => {
  const checked = await finalizeAnswer(draft, confirm);
  assert.deepEqual(checked, { text: clean, status: "revised", count: 2 });
});

test("keeps normal prose and explicit errata, citations, code and quotations", async () => {
  const text = ["正常答复 [1]。", "> 原题? 更正：原文。", "`示例? 更正：代码` 后续内容。",
    "~~~", "示例? 更正：代码", "~~~", "    示例? 更正：代码", "## 勘误：", "原刊题名? 更正：正式声明。",
    "## 相关链接", "[原题? 更正：链接](https://example.test)", "‘正式勘误’资料见 [8]。"].join("\n");
  assert.deepEqual(await finalizeAnswer(text, () => assert.fail("ordinary answer was sent for review")),
    { text, status: "passed", count: 0 });
});

test("rejects a review that changes the proposed deletion or threatens citation integrity", async () => {
  assert.equal((await finalizeAnswer(draft, () => [{ id: 1, remove: "[4]" }])).status, "rejected");
  assert.equal((await finalizeAnswer("旧说 [1]…更正：新说 [9]。", () => assert.fail("protected text reached editor"))).status, "rejected");
});

function runTurn({ text = draft, reason = "stop", review = confirm, onReview } = {}) {
  const runtime = new QaRuntime();
  const events = [];
  const entry = { id: "fixture", retryFile: join(work, "retry.json"), session: null };
  let subscriber;
  let calls = 0;
  const message = { role: "assistant", content: [{ type: "text", text }], stopReason: reason, usage: { input: 11, output: 12 } };
  entry.session = {
    model: {},
    setActiveToolsByName() {},
    getActiveToolNames() { return ["knowledge_search"]; },
    subscribe(fn) { subscriber = fn; return () => {}; },
    sessionManager: { getBranch() { return [{ type: "message", message }]; } },
    async prompt() {
      subscriber({ type: "message_start", message });
      subscriber({ type: "tool_execution_start", toolName: "knowledge_search", toolCallId: "one" });
      subscriber({ type: "tool_execution_end", toolName: "knowledge_search", toolCallId: "one" });
      if (reason === "stop" && text) {
        const first = "First paragraph for the streaming fixture. ".repeat(3);
        const second = first + "More text arrives while the model is still running. ".repeat(3);
        for (const partial of [first, second]) {
          subscriber({ type: "message_update", assistantMessageEvent: {
            type: "text_delta", partial: { content: [{ type: "text", text: partial }] },
          } });
          await new Promise(resolve => setTimeout(resolve, 110));
        }
        assert.equal(events.filter(([name]) => name === "delta").length, 2);
      }
      subscriber({ type: "message_end", message });
      subscriber({ type: "agent_settled", aborted: false });
    },
  };
  runtime.entries.set(entry.id, entry);
  runtime.models.reviewAnswer = ({ candidates, signal, addUsage }) => {
    calls++;
    onReview?.(runtime, signal);
    addUsage({ input: 2, output: 3 });
    return review(candidates, signal);
  };
  const completion = runtime._runTurn(entry, {
    text: "fixture question", images: [], emit: (...event) => events.push(event),
    selection: { tier: "standard", model: entry.session.model },
  });
  return completion.then(() => ({ events, calls }));
}

const payloads = (events, name) => events.filter(row => row[0] === name).map(row => row[1]);

test("draft deltas arrive before settlement and final paths receive the revised text", async () => {
  const { events, calls } = await runTurn();
  assert.equal(calls, 1);
  assert.deepEqual(payloads(events, "answer_final"), [{ text: clean }]);
  assert.deepEqual(payloads(events, "process").at(-1).blocks.filter(block => block.kind === "answer").map(block => block.text), [clean]);
  assert.deepEqual(payloads(events, "tool").map(event => event.phase), ["start", "end"]);
  assert.equal(payloads(events, "usage").at(-1).total, 28);
});

test("normal and empty turns never request an edit, and truncation never publishes a draft", async () => {
  assert.equal((await runTurn({ text: clean })).calls, 0);
  const empty = await runTurn({ text: "" });
  assert.equal(empty.calls, 0);
  assert.deepEqual(payloads(empty.events, "delta"), []);
  const truncated = await runTurn({ reason: "length" });
  assert.equal(truncated.calls, 0);
  assert.deepEqual(payloads(truncated.events, "delta"), []);
  assert.equal(payloads(truncated.events, "error")[0].code, "answer_truncated");
});

test("review rejection and explicit stop clear the provisional answer", async () => {
  const rejected = await runTurn({ review: () => [] });
  assert.equal(payloads(rejected.events, "error")[0].code, "answer_review_failed");
  assert.deepEqual(payloads(rejected.events, "answer_replace").at(-1), { text: "" });
  assert.deepEqual(payloads(rejected.events, "answer_final"), []);
  const stopped = await runTurn({ onReview: (runtime, signal) => {
    void runtime.abort("fixture");
    assert.ok(signal.aborted);
  } });
  assert.deepEqual(payloads(stopped.events, "answer_replace").at(-1), { text: "" });
  assert.deepEqual(payloads(stopped.events, "answer_final"), []);
  assert.equal(payloads(stopped.events, "done")[0].aborted, true);
});
