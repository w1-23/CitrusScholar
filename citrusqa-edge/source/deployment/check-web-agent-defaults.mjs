import assert from 'node:assert/strict';
import { once } from 'node:events';
import fs from 'node:fs/promises';
import { createServer } from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const source = process.argv[2];
assert.ok(source, 'Supply the Web Runtime source directory');
const work = await fs.mkdtemp(path.join(os.tmpdir(), 'citrus-agent-defaults-'));
let mode = '', requests = [], searches = 0;
const image = { mime: 'image/png', data: 'iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAEElEQVR4nGNgOFGBHQ0tCQAkmVAB6gj/HgAAAABJRU5ErkJggg==' };
const upstream = createServer(async (req, res) => {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  if (req.url === '/internal/knowledge/search') {
    searches += 1;
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ results: [{ source_id: 's', chunk_id: 'p', title: 'Fixture evidence', text: 'fixture result' }] }));
    return;
  }
  if (req.url !== '/internal/model/v1/chat/completions') return res.writeHead(404).end();
  const body = JSON.parse(Buffer.concat(chunks).toString());
  requests.push(body);
  const head = { id: 'fixture', object: 'chat.completion.chunk', created: 1, model: body.model };
  const frame = data => `data: ${JSON.stringify({ ...head, choices: [{ index: 0, ...data }] })}\n\n`;
  res.writeHead(200, { 'Content-Type': 'text/event-stream' });
  if (mode === 'abort') return;
  if (mode === 'tools' && requests.length <= 2) {
    const call = { index: 0, id: `tool-${requests.length}`, type: 'function', function: { name: 'knowledge_search', arguments: JSON.stringify({ query: `neutral query ${requests.length}` }) } };
    res.end(frame({ delta: { role: 'assistant', tool_calls: [call] }, finish_reason: null }) + frame({ delta: {}, finish_reason: 'tool_calls' }) + 'data: [DONE]\n\n');
  } else {
    res.end(frame({ delta: { role: 'assistant', content: 'fixture answer' }, finish_reason: null }) + frame({ delta: {}, finish_reason: mode === 'length' ? 'length' : 'stop' }) + 'data: [DONE]\n\n');
  }
});
upstream.listen(0, '127.0.0.1');
await once(upstream, 'listening');
let runtime;
try {
  Object.assign(process.env, { CITRUSWEB_RUNTIME_ENV: path.join(work, 'absent.env'), CITRUSWEB_RUNTIME: work,
    CITRUSWEB_API_BASE: `http://127.0.0.1:${upstream.address().port}`, CITRUSWEB_INTERNAL_TOKEN: 'fixture-token' });
  delete process.env.CITRUSWEB_ASK_TIMEOUT_MS;
  const { QaRuntime } = await import(pathToFileURL(path.resolve(source, 'session.mjs')));
  runtime = new QaRuntime();
  await runtime.init();
  for (const test of ['tools', 'direct', 'image', 'length', 'abort']) {
    mode = test;
    requests = [];
    const events = [];
    const controller = new AbortController();
    const timer = test === 'abort' ? setTimeout(() => controller.abort(), 400) : null;
    try {
      await runtime.ask({ conversationId: `defaults-${test}`, text: test === 'image' ? '' : 'neutral fixture', images: test === 'image' ? [image] : [],
        webEnabled: ['tools', 'image'].includes(test), signal: controller.signal, emit: (...args) => events.push(args) });
    } finally { clearTimeout(timer); }
    assert.equal(requests.length, test === 'tools' ? 3 : 1, test);
    for (const request of requests) {
      assert.deepEqual(request.messages.filter(m => ['system', 'developer'].includes(m.role)).map(m => m.content), ['请按用户的请求回答。仅当问题涉及物种，且用户未指定、对话上下文也未明确物种时，默认按柑橘相关话题理解。与物种无关的问题不适用此默认。']);
      assert.equal((request.tools ?? []).some(t => t.function.name === 'web_search'), ['tools', 'image'].includes(test));
    }
    if (test === 'tools') {
      assert.equal(searches, 2);
      assert.equal(requests.at(-1).messages.filter(m => m.role === 'tool').length, 2);
    }
    if (test === 'image') {
      const content = requests[0].messages.find(m => m.role === 'user').content;
      assert.ok(content.some(p => p.type === 'image_url'));
      assert.ok(!content.some(p => p.type === 'text' && p.text.trim()));
    }
    assert.deepEqual(events.filter(([name]) => name === 'done'), [['done', { aborted: test === 'abort' }]]);
    assert.deepEqual(events.filter(([name]) => name === 'error').map(([, row]) => row.code), test === 'length' ? ['answer_truncated'] : []);
    if (test !== 'abort') assert.ok(events.some(([name, row]) => name === 'delta' && row.text.includes('fixture answer')));
    console.log(`PASS ${test}`);
  }
} finally {
  runtime?.disposeAll();
  upstream.closeAllConnections();
  await new Promise(resolve => upstream.close(resolve));
  await fs.rm(work, { recursive: true, force: true });
}
