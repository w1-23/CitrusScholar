import { Type } from "typebox";

import { CLARIFICATION_TOOL_NAME, createClarificationTool } from "./tools/clarification.mjs";
import { config } from "./config.mjs";
import { WEB_TOOL_NAMES, createWebTools } from "./tools/web.mjs";

export { WEB_TOOL_NAMES };

/** Per-turn numbered evidence shared by all research tools. */
export class TurnState {
  constructor({ webEnabled = true, userId, conversationId } = {}) {
    this.webEnabled = webEnabled;
    this.userId = userId;
    this.conversationId = conversationId;
    this.rows = [];
    this.index = new Map();
    this.libraryLookups = new Map();
  }

  key(item) {
    if (item.kind === "web") return `web:${item.url}`;
    if (item.kind === "library") {
      if (item.source_id && item.chunk_id) {
        return JSON.stringify([item.kind, item.source_id, item.source_version, item.chunk_id]);
      }
      if (item.citation_id) return `library:citation:${item.citation_id}`;
      return JSON.stringify([item.kind, item.source_id, item.source_version, item.section, item.title, item.text]);
    }
    const scholarlyKey = (item.doi || item.title || "").toLowerCase().trim();
    return `${item.kind}:${scholarlyKey}`;
  }

  add(item) {
    const requested = item.requested_url ? this.index.get(`web:${item.requested_url}`) : undefined;
    const previous = requested ?? this.index.get(this.key(item));
    if (!previous) return this.restore({ ...item, n: this.rows.length + 1 });
    if (item.kind !== "web" || item.read_state !== "read") return previous;
    return this.update(previous, { ...item, candidate_url: previous.candidate_url ?? previous.url });
  }

  update(previous, fields) {
    const row = { ...previous, ...fields, n: previous.n };
    this.rows[row.n - 1] = row;
    for (const [key, indexed] of this.index) {
      if (indexed.n === row.n) this.index.set(key, row);
    }
    this.indexRow(row);
    return row;
  }

  indexRow(row) {
    if (row.kind !== "web") {
      this.index.set(this.key(row), row);
      return;
    }
    // An originally issued URL keeps its number even when another citation later redirects to it.
    this.index.set(`web:${row.candidate_url ?? row.url}`, row);
    for (const url of [row.url, row.requested_url]) {
      if (url && !this.index.has(`web:${url}`)) this.index.set(`web:${url}`, row);
    }
  }

  restore(row) {
    this.rows.push(row);
    this.indexRow(row);
    return row;
  }

  all() {
    return this.rows;
  }
}

async function requestJson(pathname, { body, signal, userId, conversationId } = {}) {
  const headers = { "X-Web-Internal-Token": config.internalToken };
  if (userId && conversationId) {
    headers["X-Citrus-User-Id"] = userId;
    headers["X-Citrus-Conversation-Id"] = conversationId;
  } else if (userId && pathname.startsWith("/internal/knowledge/")) {
    headers["X-Citrus-User-Id"] = userId;
  }
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(`${config.apiBase}${pathname}`, {
    method: body === undefined ? "GET" : "POST",
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
    redirect: "error",
  });
  if (response.status === 404 && pathname.startsWith("/internal/knowledge/sources/")) {
    throw new ToolFailure("source_unavailable", "未找到该文献或片段。");
  }
  if (!response.ok) {
    if (response.status === 400) {
      const payload = await response.json().catch(() => null);
      if (payload?.error?.code === "invalid_cursor") {
        throw new ToolFailure("invalid_cursor", "此检索续页已失效，请重新提交检索式。");
      }
      if (payload?.error?.code === "invalid_browse_cursor") {
        throw new ToolFailure("invalid_browse_cursor", "此阅读位置已失效，请从头打开该网页。");
      }
    }
    throw new Error("证据服务暂不可用");
  }
  return response.json();
}

function postJson(pathname, body, options) {
  return requestJson(pathname, { ...options, body });
}

function result(text, citations = [], readState = "empty") {
  return { content: [{ type: "text", text }], details: { citations, read_state: readState } };
}

class ToolFailure extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

function guardTool(tool) {
  return {
    ...tool,
    async execute(toolCallId, params, signal) {
      try {
        return await tool.execute(toolCallId, params, signal);
      } catch (error) {
        const failure = signal?.aborted
          ? new ToolFailure("cancelled", "操作已取消。")
          : error instanceof ToolFailure ? error : new ToolFailure("service_unavailable", "证据服务暂不可用。");
        return { isError: true, content: [{ type: "text", text: failure.message }], details: { failure_reason: failure.code } };
      }
    },
  };
}

function evidenceBlock(rows) {
  if (!rows.length) return "（没有检索到相关证据）";
  return rows.map((row) => {
    const evidence = row.evidence_type === "abstract" ? "摘要" : row.evidence_type === "bibliography" ? "书目记录" : "原文片段";
    const meta = [evidence, row.year, row.section, row.doi ? `doi:${row.doi}` : "", row.sources?.length ? JSON.stringify(row.sources) : row.source || "知识库"]
      .filter(Boolean).join(" · ");
    return `[${row.n}] ${row.title}${meta ? `\n    ${meta}` : ""}\n    ${String(row.text || "").slice(0, 900)}`;
  }).join("\n\n");
}

function queryOf(params) {
  const query = String(params?.query || "").trim();
  if (!query || query.length > 500) throw new ToolFailure("invalid_input", "请提供 1 至 500 字符的检索式。");
  return query;
}

function count(value, fallback, maximum) {
  return Math.min(maximum, Math.max(1, Math.trunc(value ?? fallback)));
}

function rowsOf(payload) {
  if (!Array.isArray(payload?.results)) throw new Error("证据服务返回异常");
  return payload.results;
}

function knowledgeRow(item) {
  return {
    kind: "library",
    citation_id: item.citation_id,
    source_id: item.source_id,
    source_version: item.source_version,
    source_type: item.source_type,
    chunk_id: item.chunk_id,
    ...coordinates(item, ["char_start", "char_end"]),
    ...registryEvidence(item),
    read_state: ["academic", "metadata"].includes(item.source_type) ? "metadata" : "candidate",
    evidence_type: ["academic", "metadata"].includes(item.source_type) ? "bibliography" : "passage",
    title: item.title || "知识库文献",
    section: item.section || "",
    doi: item.doi || "",
    year: item.year ?? null,
    score: Number.isFinite(item.score) ? item.score : undefined,
    text: item.text || "",
    url: item.url || "",
  };
}

// The corpus originates in Python. Its absolute and context-relative offsets count Unicode code points.
function coordinates(item, keys) {
  const fields = { offset_unit: "codepoint" };
  for (const key of keys) {
    if (Number.isSafeInteger(item[key]) && item[key] >= 0) fields[key] = item[key];
  }
  if (typeof item.located === "boolean") fields.located = item.located;
  return fields;
}

function registryEvidence(item) {
  const fields = {};
  for (const key of ["work_id", "version_id", "library", "anchor_status", "score_type"]) {
    if (typeof item[key] === "string" && item[key]) fields[key] = item[key];
  }
  if (Array.isArray(item.section_path)) fields.section_path = item.section_path.filter((part) => typeof part === "string");
  for (const key of ["page_start", "page_end"]) {
    if (Number.isSafeInteger(item[key]) && item[key] > 0) fields[key] = item[key];
  }
  if (typeof item.pdf_available === "boolean") fields.pdf_available = item.pdf_available;
  return fields;
}

function academicRow(item) {
  return {
    kind: "paper",
    read_state: "metadata",
    evidence_type: item.abstract?.trim() ? "abstract" : "bibliography",
    title: item.title || "外部文献",
    section: Array.isArray(item.authors) ? item.authors.join(", ") : item.authors || item.venue || "",
    doi: item.doi || "",
    year: item.year ?? null,
    score: 0,
    text: item.abstract || "",
    url: item.url || (item.doi ? `https://doi.org/${item.doi}` : ""),
    source: item.provider || item.source || "外部学术库",
    sources: item.sources,
  };
}

export function createTools(getTurn) {
  function activeTurn() {
    const turn = getTurn();
    if (!turn) throw new Error("当前没有进行中的问答轮次。");
    return turn;
  }

  function libraryFallback(tool) {
    return { ...tool, async execute(toolCallId, params, signal) {
      const output = await tool.execute(toolCallId, params, signal);
      const turn = activeTurn();
      const rows = output.details?.citations;
      if (!rows?.length || !turn.userId || signal?.aborted) return output;
      const inputs = rows.slice(0, 20);
      const lookupSignal = signal ? AbortSignal.any([signal, AbortSignal.timeout(3500)]) : AbortSignal.timeout(3500);
      try {
        const resolved = await postJson("/internal/knowledge/citations/resolve-library", {
          citations: inputs.map(({ kind, doi, url, title, year }) => ({ kind, doi, url, title, year: year ?? undefined })),
        }, { signal: lookupSignal, userId: turn.userId });
        if (!Array.isArray(resolved.sources) || resolved.sources.length !== inputs.length) return output;
        const links = [];
        const citations = new Map(rows.map(row => [row.n, row]));
        for (const [index, match] of resolved.sources.entries()) {
          if (!match?.source_id || !match.doi) continue;
          const sourceId = match.source_id;
          const doi = match.doi.trim().toLowerCase();
          let pending = turn.libraryLookups.get(sourceId);
          if (!pending && turn.libraryLookups.size < 3) {
            pending = postJson("/internal/knowledge/search", {
              query: params.query?.trim() || match.title || doi, limit: 5, filters: { doi },
            }, { signal: lookupSignal, userId: turn.userId }).then(result => rowsOf(result).find(item =>
              item.source_id === sourceId && typeof item.chunk_id === "string" && item.chunk_id
              && typeof item.text === "string" && item.text.trim() && item.doi?.trim().toLowerCase() === doi
              && !["academic", "metadata"].includes(item.source_type))).catch(() => undefined);
            turn.libraryLookups.set(sourceId, pending);
          }
          const hit = await pending;
          if (!hit || signal?.aborted) continue;
          const candidate = turn.add(knowledgeRow(hit));
          citations.set(candidate.n, candidate);
          links.push(`[${inputs[index].n}] -> [${candidate.n}] ${candidate.title}`);
        }
        if (!links.length) return output;
        const guidance = "同一文献库内原文候选。优先调用 source_read 核对相关段落，并引用实际读取的库内编号；保留原外部编号作为补充或回退。";
        return { ...output, content: [{ type: "text", text: `${guidance}\n${links.join("\n")}` }, ...output.content],
          details: { ...output.details, citations: [...citations.values()] } };
      } catch {
        return output;
      }
    } };
  }

  const knowledge = {
    name: "knowledge_search",
    label: "科研知识库检索",
    description: "检索 CitrusScholar 科研知识库。结果按 [1][2]… 编号返回，包含原文片段或注明来源的书目记录。",
    parameters: Type.Object({
      query: Type.String({ description: "检索式，支持中文或英文" }),
      limit: Type.Optional(Type.Number({ description: "返回条数，默认 10", minimum: 1, maximum: 12 })),
      library: Type.Optional(Type.Union([Type.Literal("core"), Type.Literal("supplement")])),
      filters: Type.Optional(Type.Object({
        species: Type.Optional(Type.String({ description: "物种标签的精确值" })),
        disease: Type.Optional(Type.String({ description: "病害标签的精确值" })),
        research_method: Type.Optional(Type.String({ description: "研究方法标签的精确值" })),
        title: Type.Optional(Type.String({ description: "登记题名的精确值" })),
        doi: Type.Optional(Type.String({ description: "文献 DOI 的精确值" })),
      }, { additionalProperties: false })),
    }),
    async execute(_toolCallId, params, signal) {
      const turn = activeTurn();
      const query = queryOf(params);
      const payload = await postJson("/internal/knowledge/search", {
        query, limit: count(params.limit, 10, 12),
        ...(params.library ? { library: params.library } : {}),
        ...(params.filters && Object.keys(params.filters).length ? { filters: params.filters } : {}),
      }, { signal, userId: turn.userId });
      const citations = [...new Set(rowsOf(payload).map((item) => turn.add(knowledgeRow(item))))];
      const state = citations.some((row) => row.read_state !== "metadata") ? "candidate" : "metadata";
      return result(evidenceBlock(citations), citations, citations.length ? state : "empty");
    },
  };

  const sourceRead = {
    name: "source_read",
    label: "读取知识库原文",
    description: "按 knowledge_search 的编号 [n] 读取知识库原文片段与上下文。书目记录请使用该记录提供的链接。",
    parameters: Type.Object({
      ref: Type.Optional(Type.String({ description: "knowledge_search 返回的编号，例如 3 或 [3]" })),
    }),
    async execute(_toolCallId, params, signal) {
      const turn = activeTurn();
      const parsed = /^(?:\[(\d+)\]|(\d+))$/.exec((params.ref ?? "").trim());
      const n = Number(parsed?.[1] ?? parsed?.[2]);
      const row = turn.all()[n - 1];
      if (row?.kind !== "library") throw new ToolFailure("invalid_input", "未知知识库编号，请先调用 knowledge_search。");
      if (["academic", "metadata"].includes(row.source_type) || !row.source_id || !row.chunk_id) {
        throw new ToolFailure("source_unavailable", "该编号没有可读取的知识库原文，请查阅其来源链接。");
      }
      const url = `/internal/knowledge/sources/${encodeURIComponent(row.source_id)}/chunks/${encodeURIComponent(row.chunk_id)}`;
      const payload = await requestJson(url, { signal, userId: turn.userId });
      const passage = typeof payload?.text === "string" ? payload.text : "";
      const context = typeof payload?.context === "string" ? payload.context : "";
      if (!passage.trim() && !context.trim()) throw new ToolFailure("empty_source", "该编号没有可读取的原文。");
      const excerpt = Array.from((context || passage)).slice(0, 8000);
      const { highlight_start, highlight_end } = payload;
      const highlight = context && Number.isSafeInteger(highlight_start) && Number.isSafeInteger(highlight_end) &&
        highlight_start >= 0 && highlight_end > highlight_start && highlight_start < excerpt.length;
      const updated = turn.update(turn.all()[n - 1], {
        char_start: undefined,
        char_end: undefined,
        located: undefined,
        ...coordinates(payload, ["char_start", "char_end"]),
        ...registryEvidence(payload),
        section: payload.section || row.section,
        canonical: payload.canonical === true ? true : undefined,
        highlight_start: highlight ? highlight_start : undefined,
        highlight_end: highlight ? Math.min(highlight_end, excerpt.length) : undefined,
        text: Array.from((passage.trim() ? passage : context)).slice(0, 8000).join(""),
        context: excerpt.join(""),
        read_state: "read",
        evidence_type: "passage",
      });
      return result(`[${n}] ${row.title}\n\n${updated.context}`, [updated], "read");
    },
  };

  const academic = {
    name: "academic_search",
    label: "学术文献检索",
    description: "检索 OpenAlex / Crossref / Europe PMC / PubMed，返回带编号的论文元数据与摘要。用 next_cursor 继续读取同一检索的下一页。",
    parameters: Type.Object({
      query: Type.Optional(Type.String({ description: "初次检索使用的 DOI、标题或关键词" })),
      cursor: Type.Optional(Type.String({ description: "上一页的 next_cursor，原样传入" })),
      providers: Type.Optional(Type.String({ description: "默认全部，逗号分隔：openalex,crossref,europepmc,pubmed" })),
      per_source: Type.Optional(Type.Integer({ minimum: 1, maximum: 25 })),
      page_size: Type.Optional(Type.Integer({ minimum: 1, maximum: 25 })),
      limit: Type.Optional(Type.Number({ description: "兼容旧调用，每个平台最多返回的条数", minimum: 1, maximum: 25 })),
    }),
    async execute(_toolCallId, params, signal) {
      const turn = activeTurn();
      if (!turn.webEnabled) throw new ToolFailure("service_unavailable", "本轮未启用外部学术检索。");
      const request = params.cursor ? { cursor: params.cursor } : {
        query: queryOf(params),
        providers: (params.providers ?? "openalex,crossref,europepmc,pubmed").replace(/\s+/g, ""),
        per_source: params.per_source ?? params.limit,
        page_size: params.page_size,
      };
      const payload = await postJson("/internal/academic/search", request,
        { signal, userId: turn.userId, conversationId: turn.conversationId });
      const citations = [...new Set(rowsOf(payload).map((item) => turn.add(academicRow(item))))];
      const { next_cursor, has_more, total, returned, remaining, provider_states } = payload;
      const pagination = { next_cursor, has_more, total, returned, remaining, provider_states };
      const text = `${evidenceBlock(citations)}\n\n检索状态：${JSON.stringify(pagination)}`;
      return result(text, citations, citations.length ? "metadata" : "empty");
    },
  };

  return [knowledge, sourceRead, ...[academic, ...createWebTools(getTurn, postJson, ToolFailure)].map(libraryFallback),
    createClarificationTool(getTurn)].map(guardTool);
}

export const LOCAL_TOOL_NAMES = ["knowledge_search", "source_read"];
export const EXTERNAL_TOOL_NAMES = ["academic_search", ...WEB_TOOL_NAMES];
export const TOOL_NAMES = [...LOCAL_TOOL_NAMES, ...EXTERNAL_TOOL_NAMES, CLARIFICATION_TOOL_NAME];
