#!/usr/bin/env node
import assert from 'node:assert/strict';
import { execFile, spawn } from 'node:child_process';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';
import { once } from 'node:events';
import fs from 'node:fs/promises';
import { createServer } from 'node:http';
import { createInterface } from 'node:readline';
import os from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const runtimeSource = process.argv[2];
if (!runtimeSource) throw new Error('Supply the Web Runtime source directory');
const work = await fs.mkdtemp(path.join(os.tmpdir(), 'citrus-runtime-retry-'));
const received = [];
const withTool = process.argv.includes('--tool');
const manual = process.argv.includes('--manual-continuation');
let searches = 0;
const imageOnly = process.argv.includes('--image-only');
const image = (imageOnly || process.argv.includes('--image')) ? {
  mime: 'image/png',
  data: 'iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAEElEQVR4nGNgOFGBHQ0tCQAkmVAB6gj/HgAAAABJRU5ErkJggg==',
} : null;
const upstream = createServer(async (req, res) => {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  if (req.url === '/internal/knowledge/search' && withTool) {
    searches += 1;
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ results: [{ source_id: 'fixture-source', chunk_id: 'fixture-chunk', title: 'Fixture evidence', text: 'fixture result' }] }));
    return;
  }
  if (req.url === '/internal/model/catalog') {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ default_tier: 'standard', models: [{ model_id: 'standard', display_name: 'Fixture model', enabled: true, capabilities: ['vision'], context_window: 128000, max_output_tokens: 8000, thinking_levels: [] }] }));
    return;
  }
  if (req.url !== '/internal/model/v1/chat/completions') {
    res.writeHead(404).end();
    return;
  }
  const body = JSON.parse(Buffer.concat(chunks).toString());
  received.push(body.messages);
  if (received.length === (withTool ? 2 : 1)) {
    res.writeHead(manual ? 400 : 503, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ error: { message: manual ? 'Invalid fixture parameter' : 'Temporary upstream service unavailable' } }));
    return;
  }
  const chunk = { id: 'fixture', object: 'chat.completion.chunk', created: 1, model: body.model };
  const frame = data => `data: ${JSON.stringify({ ...chunk, choices: [{ index: 0, ...data }] })}\n\n`;
  res.writeHead(200, { 'Content-Type': 'text/event-stream' });
  if (withTool && received.length === 1) {
    const call = { index: 0, id: 'fixture-call', type: 'function',
                   function: { name: 'knowledge_search', arguments: JSON.stringify({ query: 'fixture query' }) } };
    res.end(frame({ delta: { role: 'assistant', tool_calls: [call] }, finish_reason: null }) +
            frame({ delta: {}, finish_reason: 'tool_calls' }) + 'data: [DONE]\n\n');
  } else {
    res.end(frame({ delta: { role: 'assistant', content: 'fixture recovered answer' }, finish_reason: null }) +
            frame({ delta: {}, finish_reason: 'stop' }) + 'data: [DONE]\n\n');
  }
});
upstream.listen(0, '127.0.0.1');
await once(upstream, 'listening');
let runtime;
let runtimeProcess;
let conversationId = 'retry-fixture';
const httpFlag = process.argv.indexOf('--http');
const rollbackFlag = process.argv.indexOf('--rollback-runtime');
async function stopRuntimeProcess() {
  if (!runtimeProcess?.pid || runtimeProcess.exitCode !== null || runtimeProcess.signalCode !== null) return;
  const stopped = once(runtimeProcess, 'exit');
  runtimeProcess.kill();
  await stopped;
}

try {
  process.env.CITRUSWEB_RUNTIME_ENV = path.join(work, 'absent.env');
  process.env.CITRUSWEB_RUNTIME = work;
  process.env.CITRUSWEB_API_BASE = `http://127.0.0.1:${upstream.address().port}`;
  process.env.CITRUSWEB_INTERNAL_TOKEN = 'fixture-token';
  process.env.CITRUSWEB_ASK_TIMEOUT_MS = '15000';
  const events = [];
  if (httpFlag < 0) {
    const { QaRuntime } = await import(pathToFileURL(path.resolve(runtimeSource, 'session.mjs')));
    runtime = new QaRuntime();
    await runtime.init();
    const emit = (name, data) => events.push([name, data]);
    const submissionId = 'retry-fixture-input';
    await runtime.ask({ conversationId, submissionId, text: imageOnly ? '' : 'one fixture question', images: image ? [image] : [], emit });
    if (manual) {
      assert.ok(events.some(([name, data]) => name === 'error' && data.code === 'model_error'));
      const wrong = [];
      await runtime.ask({ conversationId, submissionId: 'wrong', resume: true, emit: (...args) => wrong.push(args) });
      assert.equal(wrong[0][1].code, 'resume_unavailable');
      if (process.argv.includes('--restart')) {
        runtime.disposeAll();
        runtime = new QaRuntime();
        await runtime.init();
      }

      await runtime.ask({ conversationId, submissionId, resume: true, emit });
    }
  } else {
    const [release, python] = process.argv.slice(httpFlag + 1, httpFlag + 3);
    if (!release || !python) throw new Error('--http requires RELEASE PYTHON');
    const reservation = createServer();
    reservation.listen(0, '127.0.0.1');
    await once(reservation, 'listening');
    const port = reservation.address().port;
    await new Promise(resolve => reservation.close(resolve));
    const startRuntime = async () => {
      runtimeProcess = spawn(process.execPath, [path.resolve(runtimeSource, 'server.mjs')], {
        env: { ...process.env, CITRUSWEB_RUNTIME_HOST: '127.0.0.1', CITRUSWEB_RUNTIME_PORT: String(port) },
        stdio: ['ignore', 'pipe', 'inherit'],
      });
      const lines = createInterface({ input: runtimeProcess.stdout });
      const started = Promise.withResolvers();
      lines.on('line', line => {
        if (line.startsWith(`[citrusweb-runtime] listening on 127.0.0.1:${port} `)) started.resolve();
      });
      runtimeProcess.once('error', started.reject);
      runtimeProcess.once('exit', code => started.reject(new Error(`Runtime exited before startup (${code})`)));
      const deadline = setTimeout(() => started.reject(new Error('Runtime startup timed out')), 8000);
      try { await started.promise; } finally { clearTimeout(deadline); }
    };
    await startRuntime();
    const api = path.resolve(release, 'web-api');
    const args = ['-B', fileURLToPath(new URL('./check-web-runtime-http.py', import.meta.url)), work];
    if (manual) args.push('--manual');
    if (process.argv.includes('--exhausted')) args.push('--exhausted');
    if (manual && process.argv.includes('--restart')) args.push('--restart');
    if (image) {
      const fixtureImage = path.join(work, 'fixture.png');
      await fs.writeFile(fixtureImage, Buffer.from(image.data, 'base64'));
      args.push('--image', fixtureImage);
    if (imageOnly) args.push('--image-only');
    }
    const runHttpCheck = promisify(execFile)(python, args, {
      cwd: api,
      timeout: 25000,
      env: { PATH: process.env.PATH, HOME: work, PYTHONPATH: api, CITRUSWEB_RUNTIME: work,
             CITRUSWEB_DB: path.join(work, 'web.sqlite3'), CITRUSWEB_FRONTEND: path.resolve(release, 'web-dist'),
             CITRUSWEB_RUNTIME_BASE: `http://127.0.0.1:${port}`, CITRUSWEB_INTERNAL_TOKEN: process.env.CITRUSWEB_INTERNAL_TOKEN,
             CITRUS_SHARED_INVITATIONS: path.join(work, 'invites.sqlite3'), CITRUSWEB_REGISTRATION_MODE: 'invite',
             CITRUS_KNOWLEDGE_READ_TOKEN: withTool ? 'test-only-'.repeat(4) : '' },
    });
    const checks = createInterface({ input: runHttpCheck.child.stdout });
    const restart = Promise.withResolvers();
    checks.on('line', line => {
      if (line !== 'restart-runtime') return;
      void (async () => {
        await stopRuntimeProcess();
        await startRuntime();
        await fs.writeFile(path.join(work, 'runtime-restarted'), 'ok');
      })().then(restart.resolve, restart.reject);
    });
    const { stdout } = await Promise.race([runHttpCheck, restart.promise.then(() => runHttpCheck)]);
    conversationId = stdout.trim().split('\n').at(-1);
    assert.match(conversationId, /^[A-Za-z0-9_-]+$/);
    console.log('PASS: packaged Web HTTP API persists the final answer and charges one submission across tool calls and retry');
  }
  assert.equal(received.length, withTool ? 3 : 2);
  const usersByAttempt = received.map(messages => messages.filter(message => message.role === 'user'));
  assert.equal(usersByAttempt[0].length, 1);
  for (const users of usersByAttempt.slice(1)) assert.deepEqual(users, usersByAttempt[0]);
  if (withTool) {
    assert.equal(searches, 1);
    assert.deepEqual(received[2], received[1]);
    assert.ok(received[2].some(message => message.role === 'tool' && JSON.stringify(message.content).includes('fixture result')));
    if (httpFlag < 0) assert.equal(events.filter(([name, data]) => name === 'tool' && data.phase === 'start').length, 1);
  }
  if (image) {
    const content = usersByAttempt[0][0].content;
    assert.ok(Array.isArray(content));
    if (imageOnly) assert.ok(!content.some(part => part.type === 'text' && part.text.trim()));
    else assert.ok(content.some(part => part.type === 'text' && part.text.includes('one fixture question')));
    assert.ok(content.some(part => part.type === 'image_url' && part.image_url.url.startsWith(`data:${image.mime};base64,`)));
  }
  if (httpFlag < 0) {
    assert.ok(events.some(([name, data]) => name === 'delta' && data.text.includes('fixture recovered answer')));
    assert.deepEqual(events.filter(([name]) => name === 'done'), Array.from({ length: manual ? 2 : 1 }, () => ['done', { aborted: false }]));
  }
  const dir = path.join(work, 'sessions', conversationId);
  const files = (await fs.readdir(dir)).filter(name => name.endsWith('.jsonl'));
  assert.equal(files.length, 1);
  const lines = (await fs.readFile(path.join(dir, files[0]), 'utf8')).trim().split('\n').map(JSON.parse);
  const users = lines.filter(entry => entry.type === 'message' && entry.message.role === 'user');
  assert.equal(users.length, 1);
  if (image) assert.ok(users[0].message.content.some(part => part.type === 'image' && part.mimeType === image.mime && part.data.length > 0));
  console.log(`PASS: Pi SDK ${manual ? 'continues the prior branch after terminal failure' : 'recovers from 503'} with one ${image ? 'image and text' : 'text'} message${withTool ? ' and reuses the knowledge result' : ''}`);
  if (rollbackFlag >= 0) {
    const legacy = process.argv[rollbackFlag + 1];
    if (!legacy || httpFlag < 0) throw new Error('--rollback-runtime requires the old runtime source and --http');
    await stopRuntimeProcess();
    const { QaRuntime } = await import(pathToFileURL(path.resolve(legacy, 'session.mjs')));
    runtime = new QaRuntime();
    await runtime.init();
    const before = received.length;
    await runtime.ask({ conversationId, text: 'fixture question after rollback', emit: () => undefined });
    assert.equal(received.length, before + 1);
    const last = received.at(-1);
    assert.deepEqual(last.filter(row => row.role === 'user')[0], usersByAttempt[0][0]);
    assert.equal(last.filter(row => row.role === 'user').length, 2);
    assert.ok(last.some(row => row.role === 'assistant' && JSON.stringify(row.content).includes('fixture recovered answer')));
    if (withTool) assert.equal(searches, 1);
    console.log('PASS: legacy runtime reopened the updated session and continued with the original history');
  }
} finally {
  if (runtime) await runtime.remove(conversationId);
  await stopRuntimeProcess();
  upstream.closeAllConnections();
  await new Promise(resolve => upstream.close(resolve));
  await fs.rm(work, { recursive: true, force: true });
}
