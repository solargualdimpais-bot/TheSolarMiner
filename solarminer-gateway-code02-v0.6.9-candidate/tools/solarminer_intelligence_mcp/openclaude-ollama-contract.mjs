import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { analysisToolRestrictions } from './scheduled-analysis-policy.mjs';

const sdkPath = process.argv[2];
assert.ok(sdkPath, 'pass the installed OpenClaude sdk.mjs path');

const root = await mkdtemp(join(tmpdir(), 'solarminer-openclaude-ollama-contract-'));
const portServer = createServer();
const sockets = new Set();
let observedRequest = null;
const assistantText = 'solarminer-openclaude-sdk-contract-ok';

portServer.on('connection', socket => {
  sockets.add(socket);
  socket.once('close', () => sockets.delete(socket));
});

portServer.on('request', async (request, response) => {
  console.log(`CONTRACT_HTTP ${request.method} ${request.url}`);
  if (request.method === 'GET' && request.url === '/api/version') {
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(JSON.stringify({ version: '0.0.0-contract-test' }));
    return;
  }
  if (request.method === 'GET' && ['/api/tags', '/api/ps'].includes(request.url)) {
    const model = { name: 'qwen3.5:9b-q4_K_M', model: 'qwen3.5:9b-q4_K_M', size: 1,
      details: { family: 'qwen', families: ['qwen'], parameter_size: '9B', quantization_level: 'Q4_K_M' } };
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(JSON.stringify({ models: [model] }));
    return;
  }
  if (request.method === 'GET' && request.url === '/api/show') {
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(JSON.stringify({ modelfile: '', parameters: '', template: '', details: { family: 'qwen' } }));
    return;
  }
  if (request.method !== 'POST' || request.url !== '/v1/chat/completions') {
    response.writeHead(404, { 'content-type': 'application/json' });
    response.end(JSON.stringify({ error: 'contract_route_not_found' }));
    return;
  }
  const chunks = [];
  for await (const chunk of request) chunks.push(chunk);
  observedRequest = {
    method: request.method,
    url: request.url,
    body: JSON.parse(Buffer.concat(chunks).toString('utf8')),
  };
  console.log(`CONTRACT_REQUEST ${JSON.stringify({ model: observedRequest.body.model,
    stream: observedRequest.body.stream, options: observedRequest.body.options ?? null })}`);
  const completion = {
    id: 'chatcmpl-solarminer-contract', object: 'chat.completion', created: 0,
    model: 'qwen3.5:9b-q4_K_M',
    choices: [{ index: 0, message: { role: 'assistant', content: assistantText }, finish_reason: 'stop' }],
  };
  if (observedRequest.body.stream === true) {
    const chunk = content => ({
      id: 'chatcmpl-solarminer-contract', object: 'chat.completion.chunk', created: 0,
      model: 'qwen3.5:9b-q4_K_M', choices: [{ index: 0, delta: content, finish_reason: null }],
    });
    response.writeHead(200, { 'content-type': 'text/event-stream; charset=utf-8' });
    response.end([
      `data: ${JSON.stringify(chunk({ role: 'assistant', content: assistantText }))}\n\n`,
      `data: ${JSON.stringify({ ...chunk({}), choices: [{ index: 0, delta: {}, finish_reason: 'stop' }] })}\n\n`,
      'data: [DONE]\n\n',
    ].join(''));
  } else {
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(JSON.stringify(completion));
  }
});

try {
  await new Promise((resolve, reject) => {
    portServer.once('error', reject);
    portServer.listen(0, '127.0.0.1', resolve);
  });
  const address = portServer.address();
  const env = {
    HOME: root,
    CLAUDE_CODE_USE_OPENAI: '1',
    OPENAI_BASE_URL: `http://127.0.0.1:${address.port}/v1`,
    OPENAI_API_KEY: 'ollama-local',
    OPENAI_MODEL: 'qwen3.5:9b-q4_K_M',
  };
  process.env.HOME = root;
  console.log('CONTRACT_STAGE importing OpenClaude SDK');
  const { query } = await import(pathToFileURL(sdkPath).href);
  console.log('CONTRACT_STAGE SDK imported; creating query');
  const agent = query({
    prompt: 'Reply with exactly the fixture response.',
    options: {
      cwd: root,
      model: 'qwen3.5:9b-q4_K_M',
      permissionMode: 'default',
      ...analysisToolRestrictions({ scheduledTopicId: 'gateway_communication' }),
      settingSources: [],
      env,
      canUseTool: async () => ({ behavior: 'deny', message: 'contract test does not permit tools' }),
    },
  });

  let assistantContent = '';
  let watchdog;
  try {
    console.log('CONTRACT_STAGE consuming SDK response');
    await Promise.race([
      (async () => {
        for await (const event of agent) {
          if (event?.type !== 'assistant') continue;
          const blocks = event.message?.content;
          if (Array.isArray(blocks)) {
            assistantContent += blocks.filter(block => block?.type === 'text' && typeof block.text === 'string')
              .map(block => block.text).join('');
          }
        }
      })(),
      new Promise((_, reject) => {
        watchdog = setTimeout(() => {
          agent.close();
          reject(new Error('OpenClaude SDK Ollama contract test timed out'));
        }, 45_000);
      }),
    ]);
  } finally {
    clearTimeout(watchdog);
    agent.close();
  }

  assert.equal(observedRequest?.method, 'POST');
  assert.equal(observedRequest?.url, '/v1/chat/completions');
  assert.equal(observedRequest?.body?.model, 'qwen3.5:9b-q4_K_M');
  assert.equal(observedRequest?.body?.stream, true,
    'OpenClaude must use Ollama’s supported streaming Chat Completions endpoint');
  const exposedToolNames = (observedRequest?.body?.tools || []).map(item => item?.function?.name || item?.name).filter(Boolean);
  for (const nativeTool of ['Bash', 'Read', 'Glob', 'Grep', 'Write', 'Edit']) {
    assert.equal(exposedToolNames.includes(nativeTool), false,
      `scheduled analysis must not expose native ${nativeTool} tool schemas`);
  }
  assert.equal(assistantContent, assistantText,
    'OpenClaude query() must yield Ollama assistant content to the host');
  console.log('PASS: OpenClaude query() sent the configured model to Ollama Chat Completions and yielded assistant text.');
} finally {
  portServer.closeAllConnections();
  for (const socket of sockets) socket.destroy();
  await Promise.race([
    new Promise(resolve => portServer.close(resolve)),
    new Promise(resolve => setTimeout(resolve, 2_000)),
  ]);
  await rm(root, { recursive: true, force: true });
}

// OpenClaude is a long-lived agent SDK and may retain process-wide handles after
// a one-shot contract request. The query has been closed and the fixture cleaned
// up above; exit explicitly so those SDK handles cannot stall CI indefinitely.
process.exit(0);
