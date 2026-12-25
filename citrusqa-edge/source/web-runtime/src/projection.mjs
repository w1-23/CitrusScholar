import { createHash } from "node:crypto";

import { config } from "./config.mjs";

const REDACTED = "[已隐藏]";
const SNAPSHOT_INTERVAL_MS = 120;
const MAX_DISPLAY_BYTES = 900_000;
const MAX_RESULT_COUNT = 25;
const READ_STATES = new Set(["candidate", "metadata", "read", "empty"]);
const FAILURE_REASONS = new Set(["invalid_input", "source_unavailable", "empty_source", "service_unavailable", "cancelled", "invalid_cursor", "invalid_browse_cursor"]);

export function safeText(value, length = 300) {
  if (typeof value !== "string") return "";
  const text = config.internalToken ? value.replaceAll(config.internalToken, REDACTED) : value;
  return text
    .replace(/-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*/gi, REDACTED)
    .replace(/\bBearer\s+[A-Za-z0-9._~+/=-]+/gi, `Bearer ${REDACTED}`)
    .replace(/\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b/g, REDACTED)
    .replace(/\b(?:sk[-_][A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|AKIA[A-Z0-9]{16})\b/g, REDACTED)
    .replace(/((?:api[-_ ]?key|access[-_ ]?token|auth[-_ ]?token|token|authorization|password|passwd|secret|cookie|credential)["']?\s*[:=]\s*)(?:"[^"\n]*"|'[^'\n]*'|[^\s,;&]+)/gi, `$1${REDACTED}`)
    .replace(/(https?:\/\/)[^/\s@]+@/gi, `$1${REDACTED}@`)
    .replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/g, "")
    .slice(0, length);
}

function preview(tool, args) {
  const out = {};
  if (!args || typeof args !== "object") return out;
  if (["academic_search", "web_search", "knowledge_search"].includes(tool)) {
    out.query = safeText(String(args.query ?? "").replace(/(https?:\/\/[^\s?#]+)[?#]\S+/gi, `$1${REDACTED}`));
    if (Number.isFinite(args.limit)) out.limit = args.limit;
  }
  if (tool === "source_read" && /^(?:\[\d{1,9}\]|\d{1,9})$/.test(args.ref)) out.ref = args.ref;
  if (tool === "web_browse") {
    try {
      const address = new URL(args.url);
      if (["https:", "http:"].includes(address.protocol) && !address.username && !address.password) out.origin = safeText(address.origin);
    } catch { /* Invalid addresses have no preview. */ }
    if (Number.isFinite(args.max_chars)) out.max_chars = args.max_chars;
  }
  if (Object.keys(args).some((key) => !Object.hasOwn(out, key))) out.redacted = true;
  return out;
}

function webSource(row) {
  if (row?.kind !== "web" || typeof row.url !== "string" || row.url.length > 2000) return null;
  try {
    const url = new URL(row.url);
    if (!["http:", "https:"].includes(url.protocol) || url.username || url.password) return null;
    url.hash = "";
    const ref = `W${createHash("sha256").update(row.candidate_url ?? url.href).digest("hex").slice(0, 12)}`;
    for (const key of [...url.searchParams.keys()]) {
      if (/token|secret|credent|auth|passwd|password|api[-_]?key|session|signature|cookie/i.test(key)) url.searchParams.delete(key);
    }
    const safeUrl = safeText(url.href, 2000);
    if (safeUrl.includes(REDACTED)) return null;
    return { ref, url: safeUrl, title: safeText(row.title || url.hostname, 280), n: row.n,
      read_state: row.read_state === "read" ? "read" : "candidate" };
  } catch {
    return null;
  }
}

/** Renderer data only. Raw tool results and provider payloads stay in the Pi session. */
export class TurnProjection {
  constructor(emit, previous, webEnabled) {
    this.emit = emit;
    this.webEnabled = webEnabled;
    // Retry snapshots from older runtimes may contain unreviewed answer blocks.
    this.blocks = previous?.blocks?.filter(block => block.kind === "process") ?? [];
    this.sources = new Map((previous?.sources ?? []).map((row) => [row.ref, row]));
    this.seq = previous?.seq ?? 0;
    this.tools = new Map();
    this.message = null;
  }

  stamp(at = Date.now()) {
    return { at, seq: ++this.seq };
  }

  mark() {
    this.dirty = true;
    this.timer ??= setTimeout(() => this.flush(), SNAPSHOT_INTERVAL_MS);
  }

  snapshot() {
    const snapshot = { blocks: this.blocks, sources: [...this.sources.values()], seq: this.seq };
    if (Buffer.byteLength(JSON.stringify(snapshot)) <= MAX_DISPLAY_BYTES) return snapshot;

    // Keep display metadata within the API storage envelope even on unusually large turns.
    const blocks = [];
    const sources = [];
    let remaining = MAX_DISPLAY_BYTES - 1024;
    for (const [entries, output] of [[snapshot.blocks, blocks], [snapshot.sources, sources]]) {
      for (const entry of [...entries].reverse()) {
        const bytes = Buffer.byteLength(JSON.stringify(entry)) + 1;
        if (bytes > remaining) break;
        output.unshift(entry);
        remaining -= bytes;
      }
    }
    return { blocks, sources, seq: snapshot.seq };
  }

  flush(force = false) {
    clearTimeout(this.timer);
    this.timer = undefined;
    if (!force && !this.dirty) return;
    this.dirty = false;
    const { blocks, sources } = this.snapshot();
    this.emit("process", { blocks, sources });
  }

  newProcessBlock() {
    const stamp = this.stamp();
    const block = { kind: "process", id: `process-${stamp.seq}`, ...stamp, items: [] };
    this.blocks.push(block);
    return block;
  }

  startMessage() {
    this.message = { reasoning: new Map() };
  }

  updateAnswer(message) {
    this.answerDraft = message.content.filter(part => part.type === "text").map(part => part.text).join("").slice(0, 80_000);
    this.answerTimer ??= setTimeout(() => this.flushAnswer(), 80);
  }

  flushAnswer(complete = false) {
    clearTimeout(this.answerTimer);
    this.answerTimer = undefined;
    const draft = safeText(this.answerDraft ?? "", 80_000).trimStart();
    // Keep an unfinished suffix off the wire while the sanitiser sees more context.
    const prefix = draft.slice(0, Math.max(0, draft.length - 64));
    const text = complete ? draft : prefix.replace(/[^\s\u3002\uff01\uff1f]*$/u, "");
    if (text === this.answerShown || (!text && !this.answerShown)) return;
    const previous = this.answerShown ?? "";
    if (text.startsWith(previous)) this.emit("delta", { text: text.slice(previous.length), draft: true });
    else this.emit("answer_replace", { text });
    this.answerShown = text;
  }

  clearAnswer() {
    clearTimeout(this.answerTimer);
    this.answerTimer = undefined;
    this.answerDraft = "";
    if (this.answerShown) this.emit("answer_replace", { text: "" });
    this.answerShown = "";
  }

  finishAnswerMessage(message) {
    if (message.stopReason === "stop") {
      this.updateAnswer(message);
      this.flushAnswer(true);
      return;
    }
    this.clearAnswer();
    if (message.stopReason !== "toolUse" && !message.content.some(part => part.type === "toolCall")) return;
    const text = safeText(message.content.filter(part => part.type === "text").map(part => part.text).join(""), 1500).trim();
    if (text) {
      const block = this.newProcessBlock();
      block.items.push({ kind: "public_note", id: `${block.id}-transition`, text });
      this.mark();
    }
  }

  publishAnswer(text) {
    clearTimeout(this.answerTimer);
    this.answerTimer = undefined;
    const stamp = this.stamp();
    this.blocks.push({ kind: "answer", id: `answer-${stamp.seq}`, ...stamp, text });
    this.emit("answer_final", { text });
    this.answerShown = text;
    this.answerDraft = "";
  }

  startReasoning(index) {
    if (!this.message) this.startMessage();
    if (this.message.reasoning.has(index)) return;
    this.message.reasoning.set(index, this.newProcessBlock());
  }

  updateReasoning(index, part) {
    if (part?.type !== "thinking" || part.redacted || part.thinkingSignature !== "reasoning_content") return;
    const text = safeText(part.thinking, 120_000);
    if (!text) return;
    this.startReasoning(index);
    const block = this.message.reasoning.get(index);
    block.items = [{ kind: "provider_reasoning", id: `${block.id}-deepseek`, text }];
    this.mark();
  }

  finishMessage(message, allowReasoning) {
    if (allowReasoning) {
      message.content.forEach((part, index) => this.updateReasoning(index, part));
    }
    if (this.message) {
      const discarded = new Set([...this.message.reasoning].filter(([index]) => {
        const part = message.content[index];
        return !allowReasoning || part?.type !== "thinking" || part.redacted || part.thinkingSignature !== "reasoning_content";
      }).map(([, block]) => block));
      if (discarded.size) this.blocks = this.blocks.filter((block) => !discarded.has(block));
    }
    this.message = null;
    this.mark();
  }

  toolStart(event) {
    const { toolCallId, toolName: name } = event;
    if (!this.toolBlock || this.blocks.at(-1) !== this.toolBlock) this.toolBlock = this.newProcessBlock();
    const stamp = this.stamp();
    const item = { kind: "tool", id: `tool-${stamp.seq}`, name,
      toolCallId: safeText(toolCallId, 120), ...stamp, args: preview(name, event.args), status: "running" };
    this.toolBlock.items.push(item);
    this.tools.set(toolCallId, item);
    this.mark();
  }

  toolEnd(event, citations) {
    if (!this.tools.has(event.toolCallId)) this.toolStart(event);
    const item = this.tools.get(event.toolCallId);
    const end = this.stamp();
    item.status = event.isError ? "failed" : "completed";
    item.endedAt = end.at;
    item.endSeq = end.seq;
    item.durationMs = event.durationMs ?? Math.max(0, end.at - item.at);
    item.count = event.isError ? 0 : Math.min(MAX_RESULT_COUNT, citations.length);
    const details = event.result?.details;
    if (event.isError) {
      item.failure_reason = FAILURE_REASONS.has(details?.failure_reason) ? details.failure_reason : "tool_error";
      item.output = item.failure_reason === "cancelled" ? "已取消" : "执行失败";
    } else {
      item.read_state = READ_STATES.has(details?.read_state) ? details.read_state : item.count ? "candidate" : "empty";
      item.output = details?.clarification_status ? "已结束范围确认" : item.read_state === "read" ? "已读取正文" : item.count ? `返回 ${item.count} 条结果` : "没有找到结果";
    }
    this.mark();
    const { count, read_state, failure_reason } = item;
    return { count, read_state, failure_reason };
  }

  recordEvidence(citations) {
    if (!this.webEnabled) return;
    for (const source of citations.map(webSource).filter(Boolean)) this.sources.set(source.ref, source);
    this.mark();
  }

  finish() {
    for (const item of this.tools.values()) {
      if (item.status !== "running") continue;
      const end = this.stamp();
      item.status = "terminated";
      item.endedAt = end.at;
      item.endSeq = end.seq;
    }
    this.flush(true);
  }
}
