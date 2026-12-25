import crypto from "node:crypto";
import http from "node:http";

import { config } from "./config.mjs";
import { QaRuntime } from "./session.mjs";
import { TOOL_NAMES } from "./tools.mjs";

const runtime = new QaRuntime();
const MAX_BODY = 24 * 1024 * 1024;

function authorized(request) {
  const supplied = String(request.headers["x-web-internal-token"] || "");
  const expected = config.internalToken;
  if (!expected || !supplied) return false;
  const left = Buffer.from(supplied);
  const right = Buffer.from(expected);
  return left.length === right.length && crypto.timingSafeEqual(left, right);
}

function json(response, status, payload) {
  const body = JSON.stringify(payload);
  response.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(body),
    "Cache-Control": "no-store",
  });
  response.end(body);
}

function readBody(request) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    request.on("data", (chunk) => {
      size += chunk.length;
      if (size > MAX_BODY) {
        reject(Object.assign(new Error("body too large"), { status: 413 }));
        request.destroy();
        return;
      }
      chunks.push(chunk);
    });
    request.on("end", () => {
      try {
        const raw = Buffer.concat(chunks).toString("utf8");
        resolve(raw ? JSON.parse(raw) : {});
      } catch {
        reject(Object.assign(new Error("invalid json"), { status: 400 }));
      }
    });
    request.on("error", reject);
  });
}

async function handleAsk(request, response, conversationId) {
  const body = await readBody(request);
  const text = String(body.text || "").trim();
  const images = Array.isArray(body.images) ? body.images : [];
  const submissionId = typeof body.submission_id === "string" && /^[A-Za-z0-9_-]{1,128}$/.test(body.submission_id)
    ? body.submission_id : undefined;
  const resume = body.resume === true;
  const thinkingLevel = body.thinking_level;
  const webEnabled = body.web_enabled;
  const researchTools = body.research_tools;
  const modelTier = body.model_tier;
  const userId = body.user_id;
  if (modelTier !== undefined && (resume || typeof modelTier !== "string" || !/^[A-Za-z0-9._/-]{1,128}$/.test(modelTier))) {
    json(response, 400, { error: { code: "invalid_model_tier", message: "模型档位无效" } });
    return;
  }
  if (userId !== undefined && (typeof userId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(userId))) {
    json(response, 400, { error: { code: "invalid_user", message: "用户标识无效" } });
    return;
  }
  if (webEnabled !== undefined && typeof webEnabled !== "boolean") {
    json(response, 400, { error: { code: "invalid_web_enabled", message: "web_enabled 必须是布尔值" } });
    return;
  }
  if (researchTools !== undefined && (!Array.isArray(researchTools) || researchTools.length > TOOL_NAMES.length ||
      researchTools.some((name) => typeof name !== "string" || name.length > 32))) {
    json(response, 400, { error: { code: "invalid_research_tools", message: "科研工具列表无效" } });
    return;
  }
  if (thinkingLevel !== undefined && (resume || !["off", "low", "high", "xhigh"].includes(thinkingLevel))) {
    json(response, 400, { error: { code: "thinking_level_unsupported", message: "此请求不支持所选推理强度" } });
    return;
  }
  if ((resume && !submissionId) || (!resume && !text && !images.length)) {
    json(response, 400, { error: { code: "empty_question", message: "缺少问题" } });
    return;
  }

  response.writeHead(200, {
    "Content-Type": "text/event-stream; charset=utf-8",
    "Cache-Control": "no-cache, no-transform",
    Connection: "keep-alive",
    "X-Accel-Buffering": "no",
  });
  response.flushHeaders?.();

  let closed = false;
  const send = (event, payload) => {
    if (closed) return;
    try {
      response.write(`event: ${event}\ndata: ${JSON.stringify(payload)}\n\n`);
    } catch {
      closed = true;
    }
  };
  const heartbeat = setInterval(() => {
    if (!closed) {
      try {
        response.write(": ping\n\n");
      } catch {
        closed = true;
      }
    }
  }, 15000);

  const cancellation = new AbortController();
  response.on("close", () => {
    closed = true;
    if (!response.writableEnded) cancellation.abort();
  });

  try {
    await runtime.ask({
      conversationId,
      text,
      images,
      submissionId,
      resume,
      thinkingLevel,
      webEnabled,
      researchTools,
      modelTier,
      userId,
      clarificationEnabled: body.clarification_enabled === true,
      signal: cancellation.signal,
      emit: (event, payload) => send(event, payload),
    });
  } catch (error) {
    send("error", {
      code: "runtime_error",
      message: "问答运行时错误",
    });
  } finally {
    clearInterval(heartbeat);
    if (!closed) {
      try {
        response.end();
      } catch {
        /* already closed */
      }
    }
  }
}

async function route(request, response) {
  const url = new URL(request.url || "/", `http://${request.headers.host || "localhost"}`);
  const pathname = url.pathname.replace(/\/+$/, "") || "/";

  if (pathname === "/health" && request.method === "GET") {
    json(response, 200, {
      status: "ok",
      service: "citrusweb-runtime",
      sessions: runtime.size,
      model: runtime.models.catalog.default_tier,
    });
    return;
  }

  if (!pathname.startsWith("/v1/")) {
    json(response, 404, { error: { code: "not_found", message: "未知接口" } });
    return;
  }

  if (!authorized(request)) {
    json(response, 401, { error: { code: "unauthorized", message: "内部调用未授权" } });
    return;
  }

  if (pathname === "/v1/shutdown" && request.method === "POST") {
    json(response, 200, { ok: true });
    runtime.disposeAll();
    setTimeout(() => process.exit(0), 50);
    return;
  }

  const match = pathname.match(/^\/v1\/sessions\/([A-Za-z0-9_-]{1,80})\/(ask|abort|clarify)$/);
  if (match) {
    const [, conversationId, action] = match;
    if (action === "ask" && request.method === "POST") {
      await handleAsk(request, response, conversationId);
      return;
    }
    if (action === "clarify" && request.method === "POST") {
      const { user_id, id, answer } = await readBody(request);
      if (typeof user_id !== "string" || typeof id !== "string" || typeof answer !== "string" || answer.length > 1000) {
        json(response, 400, { error: { code: "invalid_clarification", message: "澄清回复无效" } });
        return;
      }
      const accepted = runtime.clarify(conversationId, user_id, id, answer.trim());
      json(response, accepted ? 200 : 409, { accepted });
      return;
    }
    if (action === "abort" && request.method === "POST") {
      await runtime.abort(conversationId);
      json(response, 200, { ok: true });
      return;
    }
  }

  const single = pathname.match(/^\/v1\/sessions\/([A-Za-z0-9_-]{1,80})$/);
  if (single && request.method === "DELETE") {
    await runtime.remove(single[1]);
    json(response, 200, { ok: true });
    return;
  }

  json(response, 404, { error: { code: "not_found", message: "未知接口" } });
}

const server = http.createServer((request, response) => {
  route(request, response).catch((error) => {
    const status = Number(error?.status) || 500;
    if (!response.headersSent) {
      json(response, status, {
        error: { code: status === 413 ? "too_large" : "internal_error", message: error instanceof Error ? error.message : "运行时错误" },
      });
    } else {
      try {
        response.end();
      } catch {
        /* ignore */
      }
    }
  });
});

server.requestTimeout = 0;
server.headersTimeout = 65000;

await runtime.init();

setInterval(() => runtime.sweep(), 5 * 60 * 1000).unref();

const shutdown = async () => {
  runtime.disposeAll();
  server.close(() => process.exit(0));
  setTimeout(() => process.exit(0), 3000).unref();
};
process.on("SIGTERM", shutdown);
process.on("SIGINT", shutdown);

server.listen(config.port, config.host, () => {
  console.log(`[citrusweb-runtime] listening on ${config.host}:${config.port} model=${runtime.models.catalog.default_tier}`);
});
