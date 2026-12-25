// One anonymous engine call per process. Python owns routing and concurrency.
import { readFileSync } from 'node:fs';
import { cooldownDelayFor, SESSION } from './dsh_free_search/lib/cooldown.js';
import { filterBlockedDomains, normalizeDomainList } from './dsh_free_search/lib/domain_filter.js';
import { searchExaMCP } from './dsh_free_search/lib/engines/exa.js';
import { searchParallelMCP } from './dsh_free_search/lib/engines/parallel.js';
import { EXA_MCP_URL, PARALLEL_MCP_URL } from './dsh_free_search/lib/engines/shared.js';
import { parseMcpResponseText } from './dsh_free_search/lib/mcp_adapter.js';

const MAX_BYTES = 2 * 1024 * 1024;
const ENGINES = {
  parallel: { url: PARALLEL_MCP_URL, run: (query, count, signal) => searchParallelMCP(query, count, undefined, signal) },
  exa: { url: EXA_MCP_URL, run: searchExaMCP },
};

// Adapt the upstream plugin's classifyFailure (lib/index.js in dsh-free-search
// 0.9.88). The plugin entry point itself requires the DSH runtime.
function failureClass(message, status) {
  if (status === 402 || /quota exceeded|out of quota|free quota exhausted|insufficient (credits|balance|quota)|payment required/i.test(message)) return 'quota';
  if (/anti-bot|captcha|unusual traffic|robot check|bot[- ]wall/i.test(message)) return 'bot-wall';
  if ([401, 403].includes(status) || /invalid api key|unauthorized|authentication required/i.test(message)) return 'auth';
  if (status === 429 || status >= 500 || /rate limit|timeout|timed out|abort|fetch failed|network|socket/i.test(message)) return 'transient';
  if (/parse|invalid|malformed|no data/i.test(message)) return 'invalid-response';
  return 'unknown';
}

function retryHint(value) {
  if (!value) return '';
  if (/^\d+$/.test(value)) return ` retry-after: ${value} seconds`;
  const seconds = Math.ceil((Date.parse(value) - Date.now()) / 1000);
  return Number.isFinite(seconds) ? ` retry-after: ${Math.max(1, seconds)} seconds` : '';
}

async function run({ engine, query, count, blockedDomains }) {
  if (!Object.hasOwn(ENGINES, engine) || typeof query !== 'string' || query.length > 1000 ||
      !Number.isInteger(count) || count < 1 || count > 20) {
    return { error: 'invalid-response' };
  }
  const { url, run: search } = ENGINES[engine];
  let status;
  let retryAfter;
  const fetch = globalThis.fetch;
  const deadline = AbortSignal.timeout(6000);
  // Only a POST to this engine's pinned public endpoint can leave the process.
  globalThis.fetch = async (target, options) => {
    if (String(target) !== url || options?.method !== 'POST') throw new Error('invalid search endpoint');
    const response = await fetch(target, { ...options, signal: deadline, redirect: 'error' });
    status = response.status;
    retryAfter = response.headers.get('retry-after');
    if (response.headers.get('cf-mitigated') === 'challenge') {
      await response.body?.cancel();
      throw new Error('bot-wall');
    }
    if (!response.ok) {
      await response.body?.cancel();
      return response;
    }
    const chunks = [];
    let size = 0;
    for await (const chunk of response.body) {
      size += chunk.length;
      if (size > MAX_BYTES) throw new Error('invalid search response size');
      chunks.push(chunk);
    }
    const rpc = parseMcpResponseText(Buffer.concat(chunks).toString('utf8'));
    if (!rpc || rpc.id !== JSON.parse(options.body).id) throw new Error('invalid MCP response');
    if (rpc.error) throw new Error(String(rpc.error.message ?? 'MCP error').slice(0, 400));
    if (!Array.isArray(rpc.result?.content)) throw new Error('malformed MCP result');
    if (rpc.result.isError) {
      const message = rpc.result.content.find((block) => block?.type === 'text')?.text;
      throw new Error(typeof message === 'string' ? message.slice(0, 400) : 'MCP tool error');
    }
    // Present JSON and SSE servers consistently to both pinned engine parsers.
    return new Response(`data: ${JSON.stringify(rpc)}\n\n`);
  };

  const blocked = normalizeDomainList(blockedDomains);
  try {
    const result = await search(query, count, deadline);
    const hits = filterBlockedDomains(result.sources, blocked);
    const results = hits.slice(0, count).map(({ url, title, snippet, publishedAt }) => ({
      url: typeof url === 'string' && url.length <= 2000 ? url : '',
      title: typeof title === 'string' ? title.slice(0, 500) : '',
      snippet: typeof snippet === 'string' ? snippet.slice(0, 2000) : '',
      publishedAt: typeof publishedAt === 'string' ? publishedAt.slice(0, 100) : '',
    }));
    return { results };
  } catch (error) {
    const message = String(error?.message ?? '').slice(0, 400);
    const category = deadline.aborted ? 'timeout' : failureClass(message, status);
    const delay = cooldownDelayFor(category, message + retryHint(retryAfter));
    return { error: category, rateLimited: status === 429, cooldown: delay === SESSION ? -1 : (delay ?? 0) / 1000 };
  }
}

const input = JSON.parse(readFileSync(0, 'utf8'));
const output = await run(input);
process.stdout.write(JSON.stringify(output), () => process.exit(0));
