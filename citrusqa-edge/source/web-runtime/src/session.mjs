import fs from "node:fs";
import path from "node:path";

import { getCurrentTools } from "@earendil-works/pi-ai";

import {
  DefaultResourceLoader,
  SessionManager,
  SettingsManager,
  createAgentSession,
} from "@earendil-works/pi-coding-agent";

import { config, paths } from "./config.mjs";
import { finalizeAnswer } from "./final-answer.mjs";
import { OfficialModels } from "./pi.mjs";
import { safeText, TurnProjection } from "./projection.mjs";
import { SYSTEM_PROMPT } from "./prompt.mjs";
import { EXTERNAL_TOOL_NAMES, LOCAL_TOOL_NAMES, TOOL_NAMES, TurnState, createTools } from "./tools.mjs";
import { CLARIFICATION_TOOL_NAME, TurnClarification } from "./tools/clarification.mjs";
import { TurnEvidence } from "./tools/turn-evidence.mjs";

function loadRetryPoint(entry, submissionId, userId) {
  const manager = entry.session.sessionManager;
  try {
    const saved = JSON.parse(fs.readFileSync(entry.retryFile, "utf8"));
    if (saved.submissionId !== submissionId || saved.leafId !== manager.getLeafId() ||
        saved.sessionFile !== entry.session.sessionFile || !Array.isArray(saved.citations) ||
        (saved.userId !== undefined && saved.userId !== userId)) return null;
    const parent = manager.getEntry(saved.parentId);
    if (!["user", "toolResult"].includes(parent?.message?.role)) return null;
    const turn = new TurnState({ webEnabled: saved.webEnabled !== false, userId, conversationId: entry.id });
    for (const citation of saved.citations) turn.restore(citation);
    return { parentId: saved.parentId, turn, thinkingLevel: saved.thinkingLevel, modelTier: saved.modelTier,
      process: saved.process, evidence: saved.evidence ?? { suppliedCitations: saved.citations }, clarificationUsed: saved.clarificationUsed, availableTools: Array.isArray(saved.availableTools) ? saved.availableTools : undefined };
  } catch (error) {
    if (error.code === "ENOENT" || error instanceof SyntaxError) return null;
    throw error;
  }
}

/** One conversation == one Pi session == one private directory. */
export class QaRuntime {
  constructor() {
    this.entries = new Map();
    this.creating = new Map();
    this.models = new OfficialModels();
  }

  async init() {
    await this.models.init();
  }

  get size() {
    return this.entries.size;
  }

  // ------------------------------------------------------------------ lookup
  async ensureSession(conversationId, { fresh = false } = {}) {
    const existing = this.entries.get(conversationId);
    if (existing && !fresh) {
      existing.lastUsed = Date.now();
      return existing;
    }
    if (existing && fresh) {
      this._dispose(conversationId, { keepFiles: false });
    }
    const pending = this.creating.get(conversationId);
    if (pending) return pending;
    const promise = this._create(conversationId).finally(() => this.creating.delete(conversationId));
    this.creating.set(conversationId, promise);
    return promise;
  }

  async _create(conversationId) {
    const dir = path.join(paths.sessions, conversationId);
    const work = path.join(dir, "work");
    fs.mkdirSync(work, { recursive: true });

    const entry = { id: conversationId, retryFile: path.join(dir, "retry.json"), session: null, turn: null, lastUsed: Date.now(), chain: Promise.resolve() };
    const tools = createTools(() => entry.turn);
    const webExtension = (pi) => {
      pi.on("context_with_system", ({ messages }) => {
        entry.turn?.evidence.prepare(messages);
        const tools = getCurrentTools(messages).filter(({ name }) => TOOL_NAMES.includes(name));
        // Retry starts directly from its saved branch. Rebuild the provider prompt for each request.
        const system = { role: "system", timestamp: messages[0]?.timestamp ?? Date.now(),
          content: SYSTEM_PROMPT, toolsAdded: tools };
        return { messages: [system, ...messages.filter(({ role }) => role !== "system")] };
      });
      pi.on("before_provider_headers", (event) => {
        if (entry.modelTier) event.headers["x-citrus-model-tier"] = entry.modelTier;
        event.headers["x-opencode-session"] = `citrusweb-${conversationId.slice(0, 24)}`;
      });
    };
    const resourceLoader = new DefaultResourceLoader({
      cwd: work,
      agentDir: paths.agentDir,
      noExtensions: true,
      noSkills: true,
      noPromptTemplates: true,
      noContextFiles: true,
      systemPrompt: SYSTEM_PROMPT,
      extensionFactories: [webExtension],
    });
    await resourceLoader.reload();

    const resumed = latestSessionFile(dir);
    const sessionManager = resumed ? SessionManager.open(resumed) : SessionManager.create(work, dir);
    const { session } = await createAgentSession({
      cwd: work,
      agentDir: paths.agentDir,
      modelRuntime: this.models.runtime,
      model: this.models.get().model,
      sessionManager,
      settingsManager: SettingsManager.inMemory(),
      resourceLoader,
      customTools: tools,
      tools: TOOL_NAMES,
    });
    entry.session = session;
    this.entries.set(conversationId, entry);
    this._evictIfNeeded();
    return entry;
  }

  // --------------------------------------------------------------------- ask
  async ask({ conversationId, text, images = [], emit, submissionId, resume = false, thinkingLevel,
    webEnabled = true, researchTools, userId, modelTier, clarificationEnabled = false, signal }) {
    const entry = await this.ensureSession(conversationId);
    const run = entry.chain.then(async () => {
      if (signal?.aborted) return;
      const retryPoint = resume && submissionId ? loadRetryPoint(entry, submissionId, userId) : null;
      const fail = (code, message) => {
        emit("error", { code, message });
        emit("done", { aborted: false });
      };
      if (resume && !retryPoint) return fail("resume_unavailable", "这次提交当前无法续答");
      await this.models.refresh();
      if (signal?.aborted) return;
      const selection = this.models.get(resume ? retryPoint.modelTier : modelTier);
      if (!selection) return fail("model_unavailable", "所选模型档位暂不可用");
      const level = retryPoint?.thinkingLevel ?? thinkingLevel ?? selection.defaultLevel;
      if (level !== undefined && !selection.levels.includes(level)) {
        return fail("thinking_level_unsupported", "此模型不支持所选推理强度");
      }
      if (!resume && images.length && !selection.model.input.includes("image")) {
        return fail("model_image_unsupported", "此模型不支持图片输入");
      }
      if (!retryPoint) fs.rmSync(entry.retryFile, { force: true });
      return this._runTurn(entry, { text, images, emit, retryPoint, submissionId, level, webEnabled, researchTools, userId, selection, clarificationEnabled, signal });
    });
    entry.chain = run.catch(() => {});
    return run;
  }

  async _runTurn(entry, { text, images, emit, retryPoint, submissionId, level, webEnabled, researchTools, userId, selection, clarificationEnabled, signal }) {
    const turn = retryPoint?.turn ?? new TurnState({ webEnabled, userId, conversationId: entry.id });
    const process = new TurnProjection(emit, retryPoint?.process, turn.webEnabled);
    const evidence = turn.evidence = new TurnEvidence(retryPoint?.evidence);
    const allowedTools = [...LOCAL_TOOL_NAMES, ...(turn.webEnabled ? EXTERNAL_TOOL_NAMES : [])].filter((name) =>
      (researchTools === undefined || researchTools.includes(name)) &&
      (retryPoint?.availableTools === undefined || retryPoint.availableTools.includes(name)));
    if (clarificationEnabled) {
      turn.clarification = new TurnClarification(emit, safeText, retryPoint?.clarificationUsed);
      if (!turn.clarification.used) allowedTools.push(CLARIFICATION_TOOL_NAME);
    }
    let availableTools = [];
    entry.turn = turn;
    entry.modelTier = selection.tier;
    entry.lastUsed = Date.now();
    const usage = { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 };
    const review = new AbortController();
    const addUsage = (stats) => {
      usage.input += Number(stats.input) || 0;
      usage.output += Number(stats.output) || 0;
      usage.cacheRead += Number(stats.cacheRead) || 0;
      usage.cacheWrite += Number(stats.cacheWrite) || 0;
    };
    const previousCitations = evidence.snapshot().suppliedCitations;
    let settled = false;
    let aborted = false;
    const allowReasoning = (message) => message?.provider === "citrusweb" && message.api === "openai-completions"
      && selection.levels.includes("xhigh") && message.model === selection.model.id;

    const publishEvidence = () => {
      if (aborted) return;
      const rows = evidence.acknowledge();
      if (!rows.length) return;
      process.recordEvidence(rows);
      emit("citations", { citations: rows });
    };

    const unsubscribe = entry.session.subscribe((event) => {
      if (event.type === "agent_settled") {
        settled = true;
        aborted ||= Boolean(event.aborted);
        return;
      }
      try {
        if (event.type === "message_start" && event.message?.role === "assistant") {
          process.startMessage();
        }
        if (event.type === "message_update") {
          const stream = event.assistantMessageEvent;
          if (!stream) return;
          publishEvidence();
          if (stream.type === "toolcall_start") process.clearAnswer();
          if (stream.type === "text_delta" && !aborted && !stream.partial.content.some(part => part.type === "toolCall")) {
            process.updateAnswer(stream.partial);
          }
          if (stream.type === "thinking_delta" && allowReasoning(stream.partial)) {
            process.updateReasoning(stream.contentIndex, stream.partial.content[stream.contentIndex]);
          }
          return;
        }
        if (event.type === "tool_execution_start" || event.type === "tool_execution_end") {
          if (!availableTools.includes(event.toolName)) return;
          if (event.type === "tool_execution_start") {
            emit("tool", { phase: "start", name: event.toolName, id: event.toolCallId });
            process.toolStart(event);
            return;
          }
          const citations = event.result?.details?.citations;
          const rows = !event.isError && Array.isArray(citations) ? citations : [];
          evidence.stage(event.toolCallId, rows);
          const summary = process.toolEnd(event, rows);
          emit("tool", { phase: "end", name: event.toolName, id: event.toolCallId,
            ok: !event.isError, ms: event.durationMs ?? null, ...summary });
          return;
        }
        if (event.type === "message_end" && event.message?.role === "assistant") {
          if (!["error", "aborted"].includes(event.message.stopReason)) publishEvidence();
          process.finishMessage(event.message, allowReasoning(event.message));
          if (aborted) process.clearAnswer();
          else process.finishAnswerMessage(event.message);
          if (event.message.stopReason === "error") emit("error", { code: "model_error", message: "模型调用失败" });
          if (event.message.usage) addUsage(event.message.usage);
        }
      } catch {
        /* A renderer projection failure must never break the stream. */
      }
    });

    const stop = () => {
      if (aborted) return;
      aborted = true;
      review.abort();
      if (!settled) return entry.session.abort().catch(() => {});
    };
    entry.stop = stop;
    const timer = config.askTimeoutMs > 0 ? setTimeout(stop, config.askTimeoutMs) : undefined;
    signal?.addEventListener("abort", stop, { once: true });

    try {
      const payload = (images || [])
        .filter((image) => image && image.data && image.mime)
        .slice(0, 2)
        .map((image) => ({ type: "image", data: image.data, mimeType: image.mime }));
      if (aborted) return;
      if (retryPoint) {
        // Unlike interactive tree navigation, retry keeps the original user message and image parts.
        entry.session.sessionManager.branch(retryPoint.parentId);
        entry.session.refreshContext();
      }
      if (entry.session.model !== selection.model) await entry.session.setModel(selection.model);
      if (aborted) return;
      entry.session.setActiveToolsByName(allowedTools);
      availableTools = entry.session.getActiveToolNames().filter((name) => allowedTools.includes(name));
      if (level !== undefined) entry.session.setThinkingLevel(level);
      emit("diagnostics", {
        model_tier: /^[A-Za-z0-9._/-]{1,128}$/.test(selection.tier) ? selection.tier : null,
        thinking_level: ["off", "low", "high", "xhigh"].includes(level) ? level : null,
        available_tools: availableTools,
      });
      if (retryPoint) {
        emit("reset", { reason: "retry" });
        if (previousCitations.length) emit("citations", { citations: [...previousCitations] });
        process.flush(true);
      }
      fs.rmSync(entry.retryFile, { force: true });
      if (retryPoint) await entry.session.agent.continue();
      else await entry.session.prompt(text, payload.length ? { images: payload } : undefined);
      settled = true;
      const manager = entry.session.sessionManager;
      const last = manager.getBranch().findLast((row) => row.type === "message");
      const finalMessage = last?.message?.role === "assistant" ? last.message : null;
      if (finalMessage?.stopReason === "aborted") aborted = true;
      if (!aborted && finalMessage?.stopReason === "length") {
        emit("error", { code: "answer_truncated", message: "模型输出达到长度限制，回答未完整返回。" });
      }
      if (!aborted && finalMessage?.stopReason === "stop") {
        const draft = finalMessage.content.filter(part => part.type === "text").map(part => part.text).join("");
        await this._publishFinalAnswer(draft, { entry, emit, process, selection, signal: review.signal, addUsage });
      }
      const parent = last?.parentId ? manager.getEntry(last.parentId) : null;
      if (submissionId && last?.message?.role === "assistant" && last.message.stopReason === "error" &&
          ["user", "toolResult"].includes(parent?.message?.role)) {
        const temporary = `${entry.retryFile}.tmp`;
        fs.writeFileSync(temporary, JSON.stringify({
          submissionId, parentId: parent.id, sessionFile: entry.session.sessionFile,
          leafId: manager.getLeafId(), citations: turn.all(), thinkingLevel: level,
          webEnabled: turn.webEnabled, modelTier: selection.tier, userId, availableTools, process: process.snapshot(),
          evidence: evidence.snapshot(),
          clarificationUsed: turn.clarification?.used ?? retryPoint?.clarificationUsed,
        }), { mode: 0o600 });
        fs.renameSync(temporary, entry.retryFile);
      }
    } catch {
      process.clearAnswer();
      console.error("[citrusweb-runtime] turn failed");
      emit("error", { code: "runtime_error", message: "问答运行时错误" });
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener("abort", stop);
      unsubscribe();
      entry.stop = null;
      turn.clarification?.cancel();
      entry.turn = null;
      entry.modelTier = null;
      entry.lastUsed = Date.now();
      if (aborted || process.answerDraft) process.clearAnswer();
      process.finish();
      emit("usage", { ...usage, total: usage.input + usage.output });
      emit("done", { aborted: aborted || !settled });
    }
  }

  async _publishFinalAnswer(draft, { entry, emit, process, selection, signal, addUsage }) {
    const text = safeText(draft, Number.MAX_SAFE_INTEGER).trim();
    if (!text) return;
    if (text.length > 80_000) {
      emit("error", { code: "answer_truncated", message: "模型输出达到长度限制，回答未完整返回。" });
      return;
    }
    const final = await finalizeAnswer(text, candidates => this.models.reviewAnswer({
      tier: selection.tier, candidates, conversationId: entry.id, signal, addUsage,
    }));
    if (signal.aborted) return;
    if (final.count) console.info(`[citrusweb-runtime] answer review: ${final.status}; candidates=${final.count}`);
    if (final.status === "rejected") {
      emit("error", { code: "answer_review_failed", message: "回答未能通过成稿检查，请重新提交。" });
      return;
    }
    process.publishAnswer(final.text);
  }

  // ------------------------------------------------------------- lifecycle
  clarify(conversationId, userId, id, answer) {
    const turn = this.entries.get(conversationId)?.turn;
    return turn?.userId === userId && turn.clarification?.answer(id, answer) === true;
  }

  async abort(conversationId) {
    const entry = this.entries.get(conversationId);
    if (entry?.stop) return entry.stop();
    if (entry?.session) {
      try {
        await entry.session.abort();
      } catch {
        /* already idle */
      }
    }
  }

  async remove(conversationId) {
    this._dispose(conversationId, { keepFiles: false });
  }

  _dispose(conversationId, { keepFiles = true } = {}) {
    const entry = this.entries.get(conversationId);
    if (entry) {
      entry.stop?.();
      entry.turn?.clarification?.cancel();
      try {
        entry.session?.dispose();
      } catch {
        /* dispose is best effort */
      }
      this.entries.delete(conversationId);
    }
    if (!keepFiles) {
      try {
        fs.rmSync(path.join(paths.sessions, conversationId), { recursive: true, force: true });
      } catch {
        /* already gone */
      }
    }
  }

  _evictIfNeeded() {
    if (this.entries.size <= config.maxSessions) return;
    const idle = [...this.entries.values()]
      .filter((entry) => !entry.stop && entry.session?.isIdle !== false)
      .sort((left, right) => left.lastUsed - right.lastUsed);
    for (const entry of idle) {
      if (this.entries.size <= config.maxSessions) break;
      this._dispose(entry.id, { keepFiles: true });
    }
  }

  sweep() {
    const cutoff = Date.now() - config.idleMinutes * 60 * 1000;
    for (const entry of [...this.entries.values()]) {
      if (!entry.stop && entry.lastUsed < cutoff && entry.session?.isIdle !== false) {
        this._dispose(entry.id, { keepFiles: true });
      }
    }
  }

  disposeAll() {
    for (const key of [...this.entries.keys()]) {
      this._dispose(key, { keepFiles: true });
    }
  }
}

function latestSessionFile(dir) {
  try {
    const files = fs
      .readdirSync(dir, { withFileTypes: true })
      .filter((item) => item.isFile() && item.name.endsWith(".jsonl"))
      .map((item) => path.join(dir, item.name))
      .map((file) => ({ file, at: fs.statSync(file).mtimeMs }))
      .sort((left, right) => right.at - left.at);
    return files[0]?.file || null;
  } catch {
    return null;
  }
}
