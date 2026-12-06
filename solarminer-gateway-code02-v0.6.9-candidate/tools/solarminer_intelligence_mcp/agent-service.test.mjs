import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import http from 'node:http';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const service = fileURLToPath(new URL('./agent-service.mjs', import.meta.url));
const sdkMock = `
import { appendFile } from 'node:fs/promises';
export async function* query({ prompt, options }) {
  const allowed = await options.canUseTool('mcp__solarminer__solarminer_energy_forecast_evaluation', {}, {});
  const denied = await options.canUseTool('Bash', {}, {});
  await appendFile(process.env.MOCK_REPORT, JSON.stringify({
    prompt, sessionId: options.sessionId, permissionMode: options.permissionMode, model: options.model,
    inferenceEnv: options.env,
    allowed, denied, mcpCommand: options.mcpServers.solarminer.command,
    mcpArgs: options.mcpServers.solarminer.args,
    mcpEnv: options.mcpServers.solarminer.env,
    mainKey: Boolean(process.env.OPENAI_API_KEY),
  }) + '\\n');
  yield { type: 'assistant', message: { content: [{ type: 'tool_use', id: 'snapshot-read', name: 'mcp__solarminer__solarminer_snapshot' }] } };
  yield { type: 'user', message: { content: [
    { type: 'tool_result', tool_use_id: 'snapshot-read', content: 'snapshot' },
    { type: 'tool_result', tool_use_id: 'snapshot-read', content: 'unavailable', is_error: true },
  ] } };
  yield { type: 'assistant', message: { content: [{ type: 'text', text: 'Análise baseada na ponte SolarMiner.' }] } };
  yield { type: 'result', subtype: 'error_during_execution', errors: ['mock SDK exception token=hiddenMockToken'] };
}
`;

async function unusedPort() {
  const probe = net.createServer();
  probe.listen(0, '127.0.0.1');
  await once(probe, 'listening');
  const { port } = probe.address();
  await new Promise(resolve => probe.close(resolve));
  return port;
}

async function startMockOllama(t, { installed = true, psUnavailable = false } = {}) {
  const model = 'qwen3.5:9b-q4_K_M';
  const server = http.createServer((request, response) => {
    if (request.url === '/api/ps' && psUnavailable) {
      response.destroy();
      return;
    }
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(JSON.stringify(request.url === '/api/ps' ? { models: [] } :
      { models: installed ? [{ name: model, model }] : [] }));
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => new Promise(resolve => server.close(resolve)));
  return `http://127.0.0.1:${server.address().port}/v1`;
}

test('health keeps the model installed when the loaded-model query fails', async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-intelligence-ollama-status-'));
  const port = await unusedPort();
  const sdkPath = path.join(temp, 'unused-sdk.mjs');
  await writeFile(sdkPath, 'export async function* query() {}\n');
  const ollamaBase = await startMockOllama(t, { psUnavailable: true });
  const child = spawn(process.execPath, [service], {
    env: { ...process.env, SOLARMINER_OPENCLAUDE_SDK: sdkPath,
      SOLARMINER_INTELLIGENCE_PORT: String(port), SOLARMINER_INTELLIGENCE_STATE: path.join(temp, 'state'),
      SOLARMINER_INTELLIGENCE_TOKEN: 'gateway-service-test-token-12345678901234567890',
      SOLARMINER_OLLAMA_BASE_URL: ollamaBase },
    stdio: ['ignore', 'ignore', 'pipe'],
  });
  child.testStderr = '';
  child.stderr.on('data', data => { child.testStderr += data.toString(); });
  t.after(async () => {
    child.kill();
    if (child.exitCode === null && child.signalCode === null) await once(child, 'exit').catch(() => {});
    await rm(temp, { recursive: true, force: true });
  });

  const health = await waitForHealth(port, child);
  assert.equal(health.ollama.runtime, 'available');
  assert.equal(health.ollama.installed, true);
  assert.equal(health.ollama.loaded, false);
  assert.equal(health.configured, true);
});

async function waitForHealth(port, child) {
  const until = Date.now() + 10000;
  while (Date.now() < until) {
    if (child.exitCode !== null) throw new Error(`agent exited before health: ${child.exitCode}; ${child.testStderr || ''}`);
    try {
      const response = await fetch(`http://127.0.0.1:${port}/health`);
      if (response.ok) return response.json();
    } catch { /* server is still starting */ }
    await new Promise(resolve => setTimeout(resolve, 50));
  }
  throw new Error(`agent health timeout; ${child.testStderr || ''}`);
}

test('resident agent authenticates requests, persists sessions and only allows the SolarMiner MCP read tool', async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-intelligence-'));
  const port = await unusedPort();
  const auditPort = await unusedPort();
  const mockPath = path.join(temp, 'mock-sdk.mjs');
  const reportPath = path.join(temp, 'agent-report.jsonl');
  const statePath = path.join(temp, 'state');
  const ollamaBase = await startMockOllama(t);
  const auditRequests = [];
  const auditServer = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    auditRequests.push({ method: request.method, url: request.url, authorization: request.headers.authorization,
      body: Buffer.concat(chunks).toString('utf8') });
    response.writeHead(201, { 'content-type': 'application/json' });
    response.end('{"status":"recorded"}');
  });
  auditServer.listen(auditPort, '127.0.0.1');
  await once(auditServer, 'listening');
  await writeFile(mockPath, sdkMock);
  const child = spawn(process.execPath, [service], {
    env: {
      ...process.env,
      SOLARMINER_OPENCLAUDE_SDK: mockPath,
      SOLARMINER_INTELLIGENCE_PORT: String(port),
      SOLARMINER_INTELLIGENCE_STATE: statePath,
      SOLARMINER_INTELLIGENCE_DIAGNOSTICS_LOG: path.join(temp, 'diagnostics.log'),
      SOLARMINER_INTELLIGENCE_LOCAL_TOKEN: 'local-agent-test-token-12345678901234567890',
      SOLARMINER_INTELLIGENCE_TOKEN: 'gateway-service-test-token-12345678901234567890',
      SOLARMINER_INTELLIGENCE_URL: `http://127.0.0.1:${auditPort}/api/v1/intelligence`,
      SOLARMINER_GATEWAY_CA: '/test/gateway-ca.crt',
      SOLARMINER_OLLAMA_BASE_URL: ollamaBase,
      MOCK_REPORT: reportPath,
      OPENAI_API_KEY: 'sk-test-only-not-a-real-credential-123456789',
      OPENAI_MODEL: 'reasoning-model-test',
    },
    stdio: ['ignore', 'ignore', 'pipe'],
  });
  let stderr = '';
  child.stderr.on('data', data => { stderr += data.toString(); });
  t.after(async () => {
    child.kill();
    if (child.exitCode === null && child.signalCode === null) await once(child, 'exit').catch(() => {});
    auditServer.close();
    await rm(temp, { recursive: true, force: true });
  });

  const health = await waitForHealth(port, child);
  assert.equal(health.agent, 'OpenClaude');
  assert.equal(health.configured, true);
  assert.equal(health.default_provider, 'ollama');
  assert.equal(health.ollama.installed, true);
  assert.equal(JSON.stringify(health).includes('sk-test'), false);

  const unauthorized = await fetch(`http://127.0.0.1:${port}/v1/analyze`, {
    method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ prompt: 'test' }),
  });
  assert.equal(unauthorized.status, 401);
  const unauthorizedApply = await fetch(`http://127.0.0.1:${port}/v1/apply-proposals`, {
    method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({}),
  });
  assert.equal(unauthorizedApply.status, 401);

  const headers = { authorization: 'Bearer local-agent-test-token-12345678901234567890', 'content-type': 'application/json' };
  const invalid = await fetch(`http://127.0.0.1:${port}/v1/analyze`, {
    method: 'POST', headers, body: JSON.stringify({ prompt: '' }),
  });
  assert.equal(invalid.status, 422);

  const diagnosticId = 'a1a1a1a1-a1a1-41a1-81a1-a1a1a1a1a1a1';
  for (const [index, prompt] of ['Analisa os erros recentes.', 'Compara os dados atuais com o histórico.'].entries()) {
    const response = await fetch(`http://127.0.0.1:${port}/v1/analyze`, {
      method: 'POST', headers: { ...headers, ...(index === 0 ? { 'X-SolarMiner-Diagnostic-ID': diagnosticId } : {}) },
      body: JSON.stringify({ prompt }),
    });
    const result = await response.text();
    assert.equal(response.status, 200, result);
    assert.equal(JSON.parse(result).answer, 'Análise baseada na ponte SolarMiner.');
    assert.equal(JSON.parse(result).provider, 'ollama');
  }
  const unauthorizedTraceResponse = await fetch(`http://127.0.0.1:${port}/v1/diagnostics/${diagnosticId}`);
  assert.equal(unauthorizedTraceResponse.status, 401);
  const traceResponse = await fetch(`http://127.0.0.1:${port}/v1/diagnostics/${diagnosticId}`, { headers });
  const trace = await traceResponse.json();
  assert.equal(traceResponse.status, 200);
  assert.equal(trace.state, 'completed');
  assert.equal(trace.stage, 'agent_response_ready');
  assert.equal(trace.mcp_tool_calls, 1);
  assert.equal(trace.mcp_tool_results, 2);
  assert.equal(trace.mcp_tool_failures, 1);
  assert.ok(trace.events.some(event => event.event === 'mcp_tool_failed' &&
    event.tool_name === 'mcp__solarminer__solarminer_snapshot' && event.tool_error === true));
  assert.equal(trace.sdk_messages, 4);
  assert.equal(trace.sdk_assistant_messages, 2);
  assert.equal(trace.sdk_assistant_text_blocks, 1);
  assert.equal(trace.sdk_assistant_text_chars, 'Análise baseada na ponte SolarMiner.'.length);
  assert.equal(trace.sdk_non_assistant_text_blocks, 0);
  assert.ok(trace.steps.some(step => step.stage === 'sdk_assistant_text_received'));
  assert.match(trace.error_message, /mock SDK exception/);
  const diagnosticLog = await readFile(path.join(temp, 'diagnostics.log'), 'utf8');
  assert.match(diagnosticLog, new RegExp(diagnosticId));
  assert.match(diagnosticLog, /openclaude_sdk_result_error/);
  assert.doesNotMatch(diagnosticLog, /hiddenMockToken/);
  const explicitCloud = await fetch(`http://127.0.0.1:${port}/v1/analyze`, {
    method: 'POST', headers, body: JSON.stringify({ prompt: 'Usa OpenAI apenas neste pedido.', provider: 'openai' }),
  });
  const explicitCloudBody = await explicitCloud.text();
  assert.equal(explicitCloud.status, 200, explicitCloudBody);
  assert.equal(JSON.parse(explicitCloudBody).provider, 'openai');

  const reports = (await readFile(reportPath, 'utf8')).trim().split('\n').map(line => JSON.parse(line));
  assert.equal(reports.length, 3);
  assert.equal(reports[0].sessionId, reports[1].sessionId);
  assert.equal(reports[0].permissionMode, 'default');
  assert.equal(reports[0].model, 'qwen3.5:9b-q4_K_M');
  assert.equal(reports[0].inferenceEnv.OPENAI_BASE_URL, ollamaBase);
  assert.equal(reports[0].inferenceEnv.OPENAI_API_KEY, 'ollama-local');
  assert.equal(reports[2].model, 'reasoning-model-test');
  assert.equal(reports[2].inferenceEnv.OPENAI_BASE_URL, 'https://api.openai.com/v1');
  assert.equal(reports[2].inferenceEnv.OPENAI_API_KEY, 'sk-test-only-not-a-real-credential-123456789');
  assert.deepEqual(reports[0].allowed, { behavior: 'allow' });
  assert.equal(reports[0].denied.behavior, 'deny');
  assert.equal(reports[0].mcpCommand, '/usr/bin/env');
  assert.equal(reports[0].mcpArgs[0], '-i');
  assert.deepEqual(reports[0].mcpEnv, {});
  assert.equal(reports[0].mainKey, true);
  assert.equal(stderr.includes('sk-test'), false);
  assert.equal(auditRequests.length, 3);
  assert.equal(auditRequests[0].method, 'POST');
  assert.equal(auditRequests[0].url, '/api/v1/intelligence/agent-events');
  assert.equal(auditRequests[0].authorization, 'Bearer gateway-service-test-token-12345678901234567890');
  assert.deepEqual(JSON.parse(auditRequests[0].body), { event: 'tool_denied', tool: 'Bash' });
  assert.equal(auditRequests[0].body.includes('sk-test'), false);
  assert.equal(reports[0].mcpArgs.join(' ').includes('sk-test'), false);
  assert.equal(reports[0].mcpArgs.join(' ').includes('gateway-service-test-token'), false);
});

test('resident agent distinguishes non-assistant SDK text from a final answer without exposing it', async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-intelligence-empty-stream-'));
  const port = await unusedPort();
  const mockPath = path.join(temp, 'empty-sdk.mjs');
  const ollamaBase = await startMockOllama(t);
  await writeFile(mockPath, `export async function* query() {
    yield { type: 'user', message: { content: [{ type: 'text', text: 'private SDK text must not be returned' }] } };
  }\n`);
  const child = spawn(process.execPath, [service], {
    env: { ...process.env, SOLARMINER_OPENCLAUDE_SDK: mockPath,
      SOLARMINER_INTELLIGENCE_PORT: String(port), SOLARMINER_INTELLIGENCE_STATE: path.join(temp, 'state'),
      SOLARMINER_INTELLIGENCE_LOCAL_TOKEN: 'local-agent-test-token-12345678901234567890',
      SOLARMINER_INTELLIGENCE_TOKEN: 'gateway-service-test-token-12345678901234567890',
      SOLARMINER_OLLAMA_BASE_URL: ollamaBase },
    stdio: 'ignore',
  });
  t.after(async () => {
    child.kill();
    if (child.exitCode === null && child.signalCode === null) await once(child, 'exit').catch(() => {});
    await rm(temp, { recursive: true, force: true });
  });
  await waitForHealth(port, child);
  const diagnosticId = 'b2b2b2b2-b2b2-42b2-82b2-b2b2b2b2b2b2';
  const response = await fetch(`http://127.0.0.1:${port}/v1/analyze`, {
    method: 'POST',
    headers: { authorization: 'Bearer local-agent-test-token-12345678901234567890',
      'content-type': 'application/json', 'X-SolarMiner-Diagnostic-ID': diagnosticId },
    body: JSON.stringify({ prompt: 'Consulta o estado do inversor.' }),
  });
  assert.equal(response.status, 502);
  const body = await response.json();
  assert.equal(body.error, 'analysis_returned_no_text');
  assert.equal(JSON.stringify(body).includes('private SDK text'), false);

  const trace = await (await fetch(`http://127.0.0.1:${port}/v1/diagnostics/${diagnosticId}`, {
    headers: { authorization: 'Bearer local-agent-test-token-12345678901234567890' },
  })).json();
  assert.equal(trace.state, 'failed');
  assert.equal(trace.stage, 'sdk_stream_complete_no_assistant_text');
  assert.equal(trace.error_type, 'EmptyAssistantResponse');
  assert.equal(trace.sdk_messages, 1);
  assert.equal(trace.sdk_assistant_text_blocks, 0);
  assert.equal(trace.sdk_assistant_text_chars, 0);
  assert.equal(trace.sdk_non_assistant_text_blocks, 1);
  assert.equal(JSON.stringify(trace).includes('private SDK text'), false);
});

test('provider and SDK boundary diagnostics correlate Ollama content with emitted assistant text', async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-intelligence-provider-trace-'));
  const port = await unusedPort();
  const ollamaPort = await unusedPort();
  const mockPath = path.join(temp, 'provider-sdk.mjs');
  const diagnosticId = 'c3c3c3c3-c3c3-43c3-83c3-c3c3c3c3c3c3';
  const received = [];
  const ollama = http.createServer(async (request, response) => {
    if (request.url === '/api/tags') {
      response.writeHead(200, { 'content-type': 'application/json' });
      response.end(JSON.stringify({ models: [{ name: 'qwen3.5:9b-q4_K_M', model: 'qwen3.5:9b-q4_K_M' }] }));
      return;
    }
    if (request.url === '/api/ps') {
      response.writeHead(200, { 'content-type': 'application/json' });
      response.end('{"models":[]}');
      return;
    }
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    received.push({ url: request.url, body: Buffer.concat(chunks).toString('utf8') });
    response.writeHead(200, { 'content-type': 'application/x-ndjson' });
    response.end([
      JSON.stringify({ message: { thinking: 'private reasoning', content: 'Resposta medida' }, done: false }),
      JSON.stringify({ message: { thinking: '', content: ' final' }, done: true, done_reason: 'stop' }),
    ].join('\n') + '\n');
  });
  ollama.listen(ollamaPort, '127.0.0.1');
  await once(ollama, 'listening');
  t.after(() => new Promise(resolve => ollama.close(resolve)));
  await writeFile(mockPath, `export async function* query({ prompt, options }) {
    const endpoint = options.env.OPENAI_BASE_URL.replace(/\\/v1$/, '') + '/api/chat';
    const request = new Request(endpoint, { method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ model: options.model, messages: [{ role: 'user', content: prompt }], stream: true }) });
    const response = await fetch(request);
    for await (const chunk of response.body) { void chunk; }
    yield { type: 'assistant', message: { content: [{ type: 'text', text: 'Resposta medida final' }] } };
  }\n`);
  const child = spawn(process.execPath, [service], {
    env: { ...process.env, SOLARMINER_OPENCLAUDE_SDK: mockPath,
      SOLARMINER_INTELLIGENCE_PORT: String(port), SOLARMINER_INTELLIGENCE_STATE: path.join(temp, 'state'),
      SOLARMINER_INTELLIGENCE_DIAGNOSTICS_LOG: path.join(temp, 'diagnostics.log'),
      SOLARMINER_INTELLIGENCE_TRACE_CONTENT: '1',
      SOLARMINER_INTELLIGENCE_LOCAL_TOKEN: 'local-agent-test-token-12345678901234567890',
      SOLARMINER_INTELLIGENCE_TOKEN: 'gateway-service-test-token-12345678901234567890',
      SOLARMINER_OLLAMA_BASE_URL: `http://127.0.0.1:${ollamaPort}/v1` },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let traceOutput = '';
  child.stdout.on('data', data => { traceOutput += data.toString(); });
  child.stderr.on('data', data => { traceOutput += data.toString(); });
  t.after(async () => {
    child.kill();
    if (child.exitCode === null && child.signalCode === null) await once(child, 'exit').catch(() => {});
    await rm(temp, { recursive: true, force: true });
  });
  await waitForHealth(port, child);
  const response = await fetch(`http://127.0.0.1:${port}/v1/analyze`, {
    method: 'POST', headers: { authorization: 'Bearer local-agent-test-token-12345678901234567890',
      'content-type': 'application/json', 'X-SolarMiner-Diagnostic-ID': diagnosticId },
    body: JSON.stringify({ prompt: 'Pergunta usada para correlacionar.' }),
  });
  assert.equal(response.status, 200);
  assert.equal((await response.json()).answer, 'Resposta medida final');
  assert.equal(received.length, 1);
  assert.equal(received[0].url, '/api/chat');
  assert.match(received[0].body, /Pergunta usada para correlacionar/);
  const trace = await (await fetch(`http://127.0.0.1:${port}/v1/diagnostics/${diagnosticId}`, {
    headers: { authorization: 'Bearer local-agent-test-token-12345678901234567890' },
  })).json();
  assert.equal(trace.provider_endpoint, '/api/chat');
  assert.equal(trace.provider_http_status, 200);
  assert.ok(trace.provider_stream_bytes > 0);
  assert.equal(trace.provider_reasoning_chars, 'private reasoning'.length);
  assert.equal(trace.provider_content_chars, 'Resposta medida final'.length);
  assert.equal(trace.provider_finish_reason, 'stop');
  assert.equal(trace.provider_done, true);
  assert.equal(trace.sdk_assistant_text_chars, 'Resposta medida final'.length);
  assert.ok(trace.events.some(event => event.event === 'provider_stream_text_preview'));
  assert.match(traceOutput, new RegExp(diagnosticId));
  assert.match(traceOutput, /Pergunta usada para correlacionar/);
  assert.match(traceOutput, /Resposta medida/);
  assert.doesNotMatch(traceOutput, /private reasoning/);
});

test('resident agent reports in-progress using the Gateway diagnostic contract', async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-intelligence-in-progress-'));
  const port = await unusedPort();
  const mockPath = path.join(temp, 'slow-sdk.mjs');
  const ollamaBase = await startMockOllama(t);
  await writeFile(mockPath, `export async function* query() {
    await new Promise(resolve => setTimeout(resolve, 600));
    yield { type: 'assistant', message: { content: [{ type: 'text', text: 'Resposta final.' }] } };
  }\n`);
  const child = spawn(process.execPath, [service], {
    env: { ...process.env, SOLARMINER_OPENCLAUDE_SDK: mockPath,
      SOLARMINER_INTELLIGENCE_PORT: String(port), SOLARMINER_INTELLIGENCE_STATE: path.join(temp, 'state'),
      SOLARMINER_INTELLIGENCE_LOCAL_TOKEN: 'local-agent-test-token-12345678901234567890',
      SOLARMINER_INTELLIGENCE_TOKEN: 'gateway-service-test-token-12345678901234567890',
      SOLARMINER_OLLAMA_BASE_URL: ollamaBase },
    stdio: 'ignore',
  });
  t.after(async () => {
    child.kill();
    if (child.exitCode === null && child.signalCode === null) await once(child, 'exit').catch(() => {});
    await rm(temp, { recursive: true, force: true });
  });
  await waitForHealth(port, child);
  const diagnosticId = 'e4e4e4e4-e4e4-44e4-84e4-e4e4e4e4e4e4';
  const analysis = fetch(`http://127.0.0.1:${port}/v1/analyze`, {
    method: 'POST',
    headers: { authorization: 'Bearer local-agent-test-token-12345678901234567890',
      'content-type': 'application/json', 'X-SolarMiner-Diagnostic-ID': diagnosticId },
    body: JSON.stringify({ prompt: 'Responde brevemente.' }),
  });
  await new Promise(resolve => setTimeout(resolve, 100));
  const trace = await (await fetch(`http://127.0.0.1:${port}/v1/diagnostics/${diagnosticId}`, {
    headers: { authorization: 'Bearer local-agent-test-token-12345678901234567890' },
  })).json();
  assert.equal(trace.state, 'in_progress');
  assert.equal(trace.stage, 'sdk_stream_wait');
  const response = await analysis;
  assert.equal(response.status, 200);
  assert.equal((await response.json()).answer, 'Resposta final.');
});

test('resident agent returns an explicit 504 when the OpenClaude SDK aborts inference', async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-intelligence-timeout-'));
  const port = await unusedPort();
  const mockPath = path.join(temp, 'timeout-sdk.mjs');
  const ollamaBase = await startMockOllama(t);
  await writeFile(mockPath, `export async function* query() { const error = new Error('aborted'); error.name = 'AbortError'; throw error; }\n`);
  const child = spawn(process.execPath, [service], {
    env: { ...process.env, SOLARMINER_OPENCLAUDE_SDK: mockPath,
      SOLARMINER_INTELLIGENCE_PORT: String(port), SOLARMINER_INTELLIGENCE_STATE: path.join(temp, 'state'),
      SOLARMINER_INTELLIGENCE_LOCAL_TOKEN: 'local-agent-test-token-12345678901234567890',
      SOLARMINER_INTELLIGENCE_TOKEN: 'gateway-service-test-token-12345678901234567890',
      SOLARMINER_OLLAMA_BASE_URL: ollamaBase },
    stdio: 'ignore',
  });
  t.after(async () => {
    child.kill();
    if (child.exitCode === null && child.signalCode === null) await once(child, 'exit').catch(() => {});
    await rm(temp, { recursive: true, force: true });
  });
  await waitForHealth(port, child);
  const response = await fetch(`http://127.0.0.1:${port}/v1/analyze`, {
    method: 'POST',
    headers: { authorization: 'Bearer local-agent-test-token-12345678901234567890', 'content-type': 'application/json' },
    body: JSON.stringify({ prompt: 'Teste de timeout.' }),
  });
  assert.equal(response.status, 504);
  assert.deepEqual(await response.json(), { error: 'analysis_timeout', error_type: 'AbortError' });
});

test('resident agent preserves only the upstream HTTP status when the SDK rejects a provider response', async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-intelligence-provider-status-'));
  const port = await unusedPort();
  const mockPath = path.join(temp, 'provider-error-sdk.mjs');
  const ollamaBase = await startMockOllama(t);
  await writeFile(mockPath, `export async function* query() {
    const error = new Error('private provider response body'); error.name = 'APIError'; error.status = 500; throw error;
  }\n`);
  const child = spawn(process.execPath, [service], {
    env: { ...process.env, SOLARMINER_OPENCLAUDE_SDK: mockPath,
      SOLARMINER_INTELLIGENCE_PORT: String(port), SOLARMINER_INTELLIGENCE_STATE: path.join(temp, 'state'),
      SOLARMINER_INTELLIGENCE_LOCAL_TOKEN: 'local-agent-test-token-12345678901234567890',
      SOLARMINER_INTELLIGENCE_TOKEN: 'gateway-service-test-token-12345678901234567890',
      SOLARMINER_OLLAMA_BASE_URL: ollamaBase },
    stdio: 'ignore',
  });
  t.after(async () => {
    child.kill();
    if (child.exitCode === null && child.signalCode === null) await once(child, 'exit').catch(() => {});
    await rm(temp, { recursive: true, force: true });
  });
  await waitForHealth(port, child);
  const diagnosticId = 'd3d3d3d3-d3d3-43d3-83d3-d3d3d3d3d3d3';
  const response = await fetch(`http://127.0.0.1:${port}/v1/analyze`, {
    method: 'POST',
    headers: { authorization: 'Bearer local-agent-test-token-12345678901234567890',
      'content-type': 'application/json', 'X-SolarMiner-Diagnostic-ID': diagnosticId },
    body: JSON.stringify({ prompt: 'Responde brevemente.' }),
  });
  assert.equal(response.status, 502);
  assert.equal(JSON.stringify(await response.json()).includes('private provider response body'), false);
  const trace = await (await fetch(`http://127.0.0.1:${port}/v1/diagnostics/${diagnosticId}`, {
    headers: { authorization: 'Bearer local-agent-test-token-12345678901234567890' },
  })).json();
  assert.equal(trace.provider_http_status, 500);
  assert.equal(trace.error_type, 'APIError');
});

test('resident agent identifies permission failures without exposing paths or exception text', async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-intelligence-permission-'));
  const port = await unusedPort();
  const mockPath = path.join(temp, 'permission-sdk.mjs');
  const ollamaBase = await startMockOllama(t);
  await writeFile(mockPath, `export async function* query() { const error = new Error('secret path /root/private'); error.code = 'EACCES'; throw error; }\n`);
  const child = spawn(process.execPath, [service], {
    env: { ...process.env, SOLARMINER_OPENCLAUDE_SDK: mockPath,
      SOLARMINER_INTELLIGENCE_PORT: String(port), SOLARMINER_INTELLIGENCE_STATE: path.join(temp, 'state'),
      SOLARMINER_INTELLIGENCE_LOCAL_TOKEN: 'local-agent-test-token-12345678901234567890',
      SOLARMINER_INTELLIGENCE_TOKEN: 'gateway-service-test-token-12345678901234567890',
      SOLARMINER_OLLAMA_BASE_URL: ollamaBase },
    stdio: 'ignore',
  });
  t.after(async () => {
    child.kill();
    if (child.exitCode === null && child.signalCode === null) await once(child, 'exit').catch(() => {});
    await rm(temp, { recursive: true, force: true });
  });
  await waitForHealth(port, child);
  const response = await fetch(`http://127.0.0.1:${port}/v1/analyze`, {
    method: 'POST',
    headers: { authorization: 'Bearer local-agent-test-token-12345678901234567890', 'content-type': 'application/json' },
    body: JSON.stringify({ prompt: 'Teste de permissões.' }),
  });
  assert.equal(response.status, 503);
  const result = await response.json();
  assert.equal(result.error, 'intelligence_permission_denied');
  assert.equal(result.error_code, 'EACCES');
  assert.equal(result.error_type, 'Error');
  assert.equal(JSON.stringify(result).includes('/root/private'), false);
});

test('resident agent defaults to local Ollama without OpenAI credentials and requires a key only for explicit cloud requests', async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-intelligence-no-key-'));
  const port = await unusedPort();
  const mockPath = path.join(temp, 'unused-sdk.mjs');
  const ollamaBase = await startMockOllama(t);
  await writeFile(mockPath, 'export async function* query() {}\n');
  const child = spawn(process.execPath, [service], {
    env: {
      ...process.env,
      SOLARMINER_OPENCLAUDE_SDK: mockPath,
      SOLARMINER_INTELLIGENCE_PORT: String(port),
      SOLARMINER_INTELLIGENCE_STATE: path.join(temp, 'state'),
      SOLARMINER_INTELLIGENCE_LOCAL_TOKEN: 'local-agent-test-token-12345678901234567890',
      SOLARMINER_INTELLIGENCE_TOKEN: 'gateway-service-test-token-12345678901234567890',
      OPENAI_API_KEY: '',
      OPENAI_MODEL: 'reasoning-model-test',
      SOLARMINER_OLLAMA_BASE_URL: ollamaBase,
    },
    stdio: ['ignore', 'ignore', 'pipe'],
  });
  child.testStderr = '';
  child.stderr.on('data', data => { child.testStderr += data.toString(); });
  t.after(async () => {
    child.kill();
    if (child.exitCode === null && child.signalCode === null) await once(child, 'exit').catch(() => {});
    await rm(temp, { recursive: true, force: true });
  });
  await waitForHealth(port, child);
  const headers = { authorization: 'Bearer local-agent-test-token-12345678901234567890', 'content-type': 'application/json' };
  const local = await fetch(`http://127.0.0.1:${port}/v1/analyze`, {
    method: 'POST', headers, body: JSON.stringify({ prompt: 'Test' }),
  });
  assert.equal(local.status, 502, 'the empty mock intentionally returns no answer, but provider resolution must remain local');
  const noKey = await fetch(`http://127.0.0.1:${port}/v1/analyze`, {
    method: 'POST', headers, body: JSON.stringify({ prompt: 'Test', provider: 'openai' }),
  });
  assert.equal(noKey.status, 503);
  assert.equal((await noKey.json()).error, 'openai_credential_not_configured');
  const oversized = await fetch(`http://127.0.0.1:${port}/v1/analyze`, {
    method: 'POST', headers, body: 'x'.repeat(13000),
  });
  assert.equal(oversized.status, 413);
});

test('development session confines source edits to its isolated checkout and still denies shell and protected files', async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-intelligence-development-'));
  const port = await unusedPort();
  const auditPort = await unusedPort();
  const workspace = path.join(temp, 'workspace');
  await mkdir(path.join(workspace, 'src'), { recursive: true });
  await mkdir(path.join(workspace, 'tests'), { recursive: true });
  await mkdir(path.join(workspace, 'src', 'solarminer_gateway'), { recursive: true });
  await mkdir(path.join(workspace, 'packaging'), { recursive: true });
  await mkdir(path.join(workspace, 'tools', 'solarminer_intelligence_mcp'), { recursive: true });
  await mkdir(path.join(workspace, 'web', 'pwa', 'tests'), { recursive: true });
  await writeFile(path.join(workspace, 'src', 'engine.py'), 'def calculate(): return 1\n');
  await writeFile(path.join(workspace, 'src', 'solarminer_gateway', 'app.py'), '# protected gateway API\n');
  await writeFile(path.join(workspace, 'src', 'solarminer_gateway', 'energy_engine.py'), '# protected energy engine\n');
  await writeFile(path.join(workspace, 'packaging', 'solarminer-intelligence.service'), '# protected service unit\n');
  await writeFile(path.join(workspace, 'tools', 'solarminer_intelligence_mcp', 'agent-service.mjs'), '// protected agent control\n');
  await writeFile(path.join(workspace, 'web', 'pwa', 'tests', 'existing.test.js'), '// existing PWA test\n');
  await writeFile(path.join(workspace, 'tests', 'test_existing.py'), 'def test_existing(): assert True\n');
  const mockPath = path.join(temp, 'mock-sdk.mjs');
  const reportPath = path.join(temp, 'tool-report.json');
  const ollamaBase = await startMockOllama(t);
  await writeFile(mockPath, `
import { writeFile } from 'node:fs/promises';
export async function* query({ options }) {
  const root = process.env.MOCK_WORKSPACE;
  const tools = {
    sourceEdit: await options.canUseTool('Edit', { file_path: root + '/src/engine.py' }),
    addRegressionTest: await options.canUseTool('Write', { file_path: root + '/tests/test_new.py' }),
    addPwaRegressionTest: await options.canUseTool('Write', { file_path: root + '/web/pwa/tests/new.test.js' }),
    workspaceTests: await options.canUseTool('mcp__solarminer__solarminer_validate_intelligence_workspace', { suite: 'intelligence' }),
    existingTestEdit: await options.canUseTool('Edit', { file_path: root + '/tests/test_existing.py' }),
    nestedExistingTestEdit: await options.canUseTool('Edit', { file_path: root + '/web/pwa/tests/existing.test.js' }),
    gatewayApiEdit: await options.canUseTool('Edit', { file_path: root + '/src/solarminer_gateway/app.py' }),
    energyEngineEdit: await options.canUseTool('Edit', { file_path: root + '/src/solarminer_gateway/energy_engine.py' }),
    serviceUnitEdit: await options.canUseTool('Edit', { file_path: root + '/packaging/solarminer-intelligence.service' }),
    agentControlEdit: await options.canUseTool('Edit', { file_path: root + '/tools/solarminer_intelligence_mcp/agent-service.mjs' }),
    traversal: await options.canUseTool('Edit', { file_path: root + '/../../outside.py' }),
    shell: await options.canUseTool('Bash', { command: 'echo unsafe' }),
    mcpRead: await options.canUseTool('mcp__solarminer__solarminer_snapshot', {}, {}),
    cwd: options.cwd,
  };
  await writeFile(process.env.MOCK_REPORT, JSON.stringify(tools));
  yield { type: 'assistant', message: { content: [{ type: 'text', text: 'Alteração isolada preparada.' }] } };
}
`);
  const auditRequests = [];
  const auditServer = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    auditRequests.push(JSON.parse(Buffer.concat(chunks).toString('utf8')));
    response.writeHead(201, { 'content-type': 'application/json' });
    response.end('{"status":"recorded"}');
  });
  auditServer.listen(auditPort, '127.0.0.1');
  await once(auditServer, 'listening');
  const child = spawn(process.execPath, [service], {
    env: {
      ...process.env,
      SOLARMINER_OPENCLAUDE_SDK: mockPath,
      SOLARMINER_INTELLIGENCE_PORT: String(port),
      SOLARMINER_INTELLIGENCE_STATE: path.join(temp, 'state'),
      SOLARMINER_INTELLIGENCE_DEV_WORKSPACE: workspace,
      SOLARMINER_INTELLIGENCE_LOCAL_TOKEN: 'local-agent-test-token-12345678901234567890',
      SOLARMINER_INTELLIGENCE_TOKEN: 'gateway-service-test-token-12345678901234567890',
      SOLARMINER_INTELLIGENCE_URL: `http://127.0.0.1:${auditPort}/api/v1/intelligence`,
      OPENAI_API_KEY: 'sk-test-only-not-a-real-credential-123456789', OPENAI_MODEL: 'reasoning-model-test',
      SOLARMINER_OLLAMA_BASE_URL: ollamaBase,
      MOCK_WORKSPACE: workspace, MOCK_REPORT: reportPath,
    },
    stdio: ['ignore', 'ignore', 'pipe'],
  });
  child.testStderr = '';
  child.stderr.on('data', data => { child.testStderr += data.toString(); });
  t.after(async () => {
    child.kill();
    if (child.exitCode === null && child.signalCode === null) await once(child, 'exit').catch(() => {});
    auditServer.close();
    await rm(temp, { recursive: true, force: true });
  });
  await waitForHealth(port, child);
  const response = await fetch(`http://127.0.0.1:${port}/v1/develop`, {
    method: 'POST',
    headers: { authorization: 'Bearer local-agent-test-token-12345678901234567890', 'content-type': 'application/json' },
    body: JSON.stringify({ prompt: 'Corrige o erro confirmado e acrescenta teste.' }),
  });
  assert.equal(response.status, 200, await response.text());
  const report = JSON.parse(await readFile(reportPath, 'utf8'));
  assert.equal(report.cwd, workspace);
  assert.deepEqual(report.sourceEdit, { behavior: 'allow' });
  assert.deepEqual(report.addRegressionTest, { behavior: 'allow' });
  assert.deepEqual(report.addPwaRegressionTest, { behavior: 'allow' });
  assert.deepEqual(report.workspaceTests, { behavior: 'allow' });
  assert.equal(report.existingTestEdit.behavior, 'deny');
  assert.equal(report.nestedExistingTestEdit.behavior, 'deny');
  assert.equal(report.gatewayApiEdit.behavior, 'deny');
  assert.equal(report.energyEngineEdit.behavior, 'deny');
  assert.equal(report.serviceUnitEdit.behavior, 'deny');
  assert.equal(report.agentControlEdit.behavior, 'deny');
  assert.equal(report.traversal.behavior, 'deny');
  assert.equal(report.shell.behavior, 'deny');
  assert.deepEqual(report.mcpRead, { behavior: 'allow' });
  assert.equal(auditRequests.length, 11);
  assert.deepEqual(auditRequests.map(item => item.tool), ['Edit', 'Write', 'Write', 'Edit', 'Edit', 'Edit', 'Edit', 'Edit', 'Edit', 'Edit', 'Bash']);
  assert.deepEqual(auditRequests.map(item => item.event), [
    'workspace_file_edit', 'workspace_file_write', 'workspace_file_write', 'tool_denied', 'tool_denied',
    'tool_denied', 'tool_denied', 'tool_denied', 'tool_denied', 'tool_denied', 'tool_denied',
  ]);
  assert.equal(auditRequests[0].path, 'src/engine.py');
});

test('scheduled analysis replaces the five-minute daily review and the old endpoint is absent', async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-intelligence-review-'));
  const port = await unusedPort();
  const auditPort = await unusedPort();
  const mockPath = path.join(temp, 'mock-sdk.mjs');
  const reportPath = path.join(temp, 'agent-report.jsonl');
  const ollamaBase = await startMockOllama(t);
  const requests = [];
  const auditServer = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    requests.push({ url: request.url, authorization: request.headers.authorization,
      body: Buffer.concat(chunks).toString('utf8') });
    response.writeHead(201, { 'content-type': 'application/json' });
    response.end('{"status":"recorded"}');
  });
  auditServer.listen(auditPort, '127.0.0.1');
  await once(auditServer, 'listening');
  await writeFile(mockPath, sdkMock);
  const child = spawn(process.execPath, [service], {
    env: { ...process.env, SOLARMINER_OPENCLAUDE_SDK: mockPath,
      SOLARMINER_INTELLIGENCE_PORT: String(port), SOLARMINER_INTELLIGENCE_STATE: path.join(temp, 'state'),
      SOLARMINER_INTELLIGENCE_LOCAL_TOKEN: 'local-agent-test-token-12345678901234567890',
      SOLARMINER_INTELLIGENCE_TOKEN: 'gateway-service-test-token-12345678901234567890',
      SOLARMINER_INTELLIGENCE_URL: `http://127.0.0.1:${auditPort}/api/v1/intelligence`,
      OPENAI_API_KEY: 'sk-test-only-not-a-real-credential-123456789', OPENAI_MODEL: 'reasoning-model-test',
      SOLARMINER_OLLAMA_BASE_URL: ollamaBase,
      MOCK_REPORT: reportPath }, stdio: 'ignore',
  });
  t.after(async () => {
    child.kill();
    if (child.exitCode === null && child.signalCode === null) await once(child, 'exit').catch(() => {});
    auditServer.close(); await rm(temp, { recursive: true, force: true });
  });
  await waitForHealth(port, child);
  const response = await fetch(`http://127.0.0.1:${port}/v1/review`, { method: 'POST',
    headers: { authorization: 'Bearer local-agent-test-token-12345678901234567890' } });
  assert.equal(response.status, 404);
  const source = await readFile(service, 'utf8');
  assert.match(source, /hour: 0/);
  assert.match(source, /hour: 4/);
  assert.match(source, /hour: 8/);
  assert.match(source, /hour: 12/);
  assert.match(source, /hour: 16/);
  assert.match(source, /hour: 20/);
  assert.match(source, /timeoutOverrideMs: 2 \* 60 \* 60 \* 1000/);
  assert.match(source, /\/analyses/);
  assert.doesNotMatch(source, /runScheduledReview/);
  assert.equal(requests.length, 0);
  assert.equal(JSON.stringify(requests).includes('sk-test'), false);
});

async function loadScheduledReportHelpers() {
  const source = await readFile(service, 'utf8');
  const start = source.indexOf('// BEGIN scheduled-report-parsing');
  const end = source.indexOf('// END scheduled-report-parsing');
  assert.ok(start !== -1 && end > start, 'scheduled report helper markers must exist');
  const code = `const sanitizeSdkError = error => ({ message: String(error?.message || error).replace(/(token=)[^\\s]+/ig, '$1[REDACTED]') });\n${source.slice(start, end)}\nexport { createFinalAnswerTracker, extractReportObject, parseScheduledReport, prepareScheduledReport, repeatedToolFailureReason, scheduledReportRepairPrompt };`;
  return import(`data:text/javascript;base64,${Buffer.from(code).toString('base64')}`);
}

async function loadDeliveryOutboxHelpers(temp) {
  const source = await readFile(service, 'utf8');
  const start = source.indexOf('// BEGIN report-delivery-outbox');
  const end = source.indexOf('// END report-delivery-outbox');
  assert.ok(start !== -1 && end > start, 'delivery outbox helper markers must exist');
  const imports = `import { lstat, mkdir, open, readdir, readFile, rename, stat, unlink } from 'node:fs/promises';\nimport { join } from 'node:path';\nimport { randomUUID } from 'node:crypto';\nconst cwd = ${JSON.stringify(temp)};\nconst base = 'https://gateway.invalid/api/v1/intelligence';\n`;
  const code = `${imports}${source.slice(start, end)}\nexport { persistDeliveryRecord, flushDeliveryOutbox };`;
  return import(`data:text/javascript;base64,${Buffer.from(code).toString('base64')}`);
}

test('delivery outbox keeps rejected requests after failed upload and removes them after retry succeeds', async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-report-delivery-outbox-'));
  t.after(() => rm(temp, { recursive: true, force: true }));
  const { persistDeliveryRecord, flushDeliveryOutbox } = await loadDeliveryOutboxHelpers(temp);
  const record = { id: '11111111-1111-5111-8111-111111111111', topic_id: 'readings',
    scheduled_for_utc: '2026-01-01T00:05:00.000Z', attempted_at: '2026-01-01T00:06:00.000Z',
    request_sha256: 'a'.repeat(64), submitted_payload: '{"report_text":"original"}',
    gateway_http_status: 422, gateway_response: 'schema rejected report', error_code: 'gateway_rejected_422',
    delivery_status: 'rejected' };
  await persistDeliveryRecord(record);
  const originalFetch = globalThis.fetch;
  const originalError = console.error;
  const originalToken = process.env.SOLARMINER_INTELLIGENCE_TOKEN;
  const requests = [];
  try {
    process.env.SOLARMINER_INTELLIGENCE_TOKEN = 'outbox-test-token';
    console.error = () => {};
    globalThis.fetch = async (url, options) => {
      requests.push({ url, body: JSON.parse(options.body) });
      return { ok: false, status: 503 };
    };
    await flushDeliveryOutbox();
    const storedPath = path.join(temp, 'report-delivery-outbox', `${record.id}.json`);
    assert.equal(JSON.parse(await readFile(storedPath, 'utf8')).submitted_payload, record.submitted_payload);
    assert.equal(requests[0].body.gateway_http_status, 422);
    assert.equal(requests[0].body.submitted_payload, record.submitted_payload);

    globalThis.fetch = async () => ({ ok: true, status: 201, json: async () => ({ status: 'recorded' }) });
    await flushDeliveryOutbox();
    await assert.rejects(readFile(storedPath, 'utf8'), error => error.code === 'ENOENT');
    assert.equal(requests[0].url, 'https://gateway.invalid/api/v1/intelligence/analysis-delivery-failures');
  } finally {
    globalThis.fetch = originalFetch;
    console.error = originalError;
    if (originalToken === undefined) delete process.env.SOLARMINER_INTELLIGENCE_TOKEN;
    else process.env.SOLARMINER_INTELLIGENCE_TOKEN = originalToken;
  }
});

const scheduledTopicFixture = { id: 'solar_forecast', title: 'Precisão da previsão solar' };
const validScheduledReport = { title: 'Precisão da previsão solar', summary: 'A avaliação foi concluída com evidência disponível.',
  findings: [{ title: 'Desvio observado', observed: 'A previsão excedeu a medição disponível.',
    suggestion: 'Verificar a calibração na próxima avaliação.', evidence: ['Energy Engine, leitura de hoje'],
    files: [], test_plan: 'Comparar previsão e medição em condições equivalentes.' }] };

test('scheduled report parser extracts one complete JSON object from narration, fences and think blocks', async () => {
  const { parseScheduledReport } = await loadScheduledReportHelpers();
  const json = JSON.stringify(validScheduledReport);
  for (const answer of [json, `Introdução do modelo.\n${json}\nFim.`, `\`\`\`json\n${json}\n\`\`\``, `<think>raciocínio omitido</think>\n${json}`]) {
    const parsed = parseScheduledReport(answer, scheduledTopicFixture);
    assert.equal(parsed.errorCode, undefined, answer.slice(0, 40));
    assert.equal(parsed.findings.length, 1);
    assert.equal(parsed.reportText, answer, 'preserve the exact model answer for diagnosis');
  }
});

test('scheduled report parser rejects ambiguous, truncated and incomplete reports', async () => {
  const { parseScheduledReport } = await loadScheduledReportHelpers();
  const json = JSON.stringify(validScheduledReport);
  const invalid = [json + '\n' + json, json.slice(0, -8), '["not a report"]',
    JSON.stringify({ ...validScheduledReport, summary: '' }),
    JSON.stringify({ ...validScheduledReport, findings: Array(4).fill(validScheduledReport.findings[0]) }),
    JSON.stringify({ ...validScheduledReport, findings: [{ ...validScheduledReport.findings[0], evidence: [] }] }),
    JSON.stringify({ summary: 'No title was returned.', findings: [] })];
  for (const answer of invalid) {
    const parsed = parseScheduledReport(answer, scheduledTopicFixture);
    assert.equal(parsed.errorCode, 'analysis_response_invalid', answer.slice(0, 50));
    assert.deepEqual(parsed.findings, []);
    assert.equal(parsed.reportText, answer);
  }
});

test('repeated tool failures are classified as failed analysis and never sent through JSON repair', async () => {
  const { prepareScheduledReport, repeatedToolFailureReason } = await loadScheduledReportHelpers();
  const stopped = 'Stopped: repeated tool failures detected.\nTool calls failed 3 times with `unknown error`.';
  assert.equal(repeatedToolFailureReason(stopped), 'analysis_tool_failures');
  assert.equal(repeatedToolFailureReason(JSON.stringify(validScheduledReport), ['Bash']), 'analysis_tool_failures');
  let repairCalls = 0;
  const parsed = await prepareScheduledReport(scheduledTopicFixture, { finalAnswer: stopped }, async () => {
    repairCalls += 1;
    return { finalAnswer: JSON.stringify(validScheduledReport) };
  });
  assert.equal(repairCalls, 0);
  assert.equal(parsed.errorCode, 'analysis_tool_failures');
  assert.equal(parsed.reportText, stopped);
  assert.deepEqual(parsed.findings, []);

  const denied = await prepareScheduledReport(scheduledTopicFixture,
    { finalAnswer: JSON.stringify(validScheduledReport), deniedTools: ['Bash'] }, async () => {
      repairCalls += 1;
      return { finalAnswer: JSON.stringify(validScheduledReport) };
    });
  assert.equal(repairCalls, 0);
  assert.equal(denied.errorCode, 'analysis_tool_failures');
  assert.match(denied.reportText, /Bash: chamada recusada pela política/);
});

test('scheduled tool errors are included in the retained report with credentials redacted', async () => {
  const { prepareScheduledReport } = await loadScheduledReportHelpers();
  const parsed = await prepareScheduledReport(scheduledTopicFixture, {
    finalAnswer: JSON.stringify(validScheduledReport),
    toolFailures: [{ tool: 'solarminer_topic_history', detail: 'Connection refused token=secret-value' }],
  }, async () => { throw new Error('unexpected repair'); });
  assert.equal(parsed.errorCode, undefined);
  assert.match(parsed.reportText, /solarminer_topic_history: Connection refused/);
  assert.match(parsed.reportText, /token=\[REDACTED\]/);
  assert.doesNotMatch(parsed.reportText, /secret-value/);
});

test('final answer tracker ignores tool narration and uses a successful SDK result only as fallback', async () => {
  const { createFinalAnswerTracker } = await loadScheduledReportHelpers();
  const text = value => [{ type: 'text', text: value }];
  const tracker = createFinalAnswerTracker();
  tracker.observe({ type: 'assistant' }, text('Vou consultar os dados.'), 1);
  tracker.observe({ type: 'assistant' }, text(JSON.stringify(validScheduledReport)), 0);
  tracker.observe({ type: 'assistant' }, text(''), 0);
  assert.deepEqual(tracker.get(), { text: JSON.stringify(validScheduledReport), source: 'assistant_text_message' });
  const fallback = createFinalAnswerTracker();
  fallback.observe({ type: 'assistant' }, text('Narração sem chamada de ferramenta.'), 1);
  fallback.observe({ type: 'result', subtype: 'success', result: JSON.stringify(validScheduledReport) }, [], 0);
  assert.deepEqual(fallback.get(), { text: JSON.stringify(validScheduledReport), source: 'sdk_result' });

  const invalidated = createFinalAnswerTracker();
  invalidated.observe({ type: 'assistant' }, text('Texto preliminar antes da ferramenta.'), 0);
  invalidated.observe({ type: 'assistant' }, text(''), 1);
  invalidated.observe({ type: 'result', subtype: 'success', result: JSON.stringify(validScheduledReport) }, [], 0);
  assert.deepEqual(invalidated.get(), { text: JSON.stringify(validScheduledReport), source: 'sdk_result' });
});

test('scheduled report gets at most one isolated no-tools formatting retry and preserves both answers', async () => {
  const { prepareScheduledReport } = await loadScheduledReportHelpers();
  const original = 'O modelo escreveu uma introdução, mas deixou o JSON incompleto.';
  const correction = JSON.stringify(validScheduledReport);
  const calls = [];
  const parsed = await prepareScheduledReport(scheduledTopicFixture, { finalAnswer: original }, async (prompt, options) => {
    calls.push({ prompt, options });
    return { finalAnswer: correction };
  });
  assert.equal(parsed.errorCode, undefined);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].options.repairMode, true);
  assert.equal(calls[0].options.scheduledTopicId, scheduledTopicFixture.id);
  const stored = JSON.parse(parsed.reportText);
  assert.equal(stored.original_response, original);
  assert.equal(stored.correction_response, correction);
  assert.ok(parsed.reportText.length < 20000, 'stored diagnostics fit the Gateway report_text contract');
});

test('scheduled report does not retry truncated source or accept a failed second attempt', async () => {
  const { prepareScheduledReport } = await loadScheduledReportHelpers();
  let calls = 0;
  const tooLong = await prepareScheduledReport(scheduledTopicFixture, { finalAnswer: 'x'.repeat(6001) }, async () => {
    calls += 1;
    return { finalAnswer: JSON.stringify(validScheduledReport) };
  });
  assert.equal(calls, 0);
  assert.equal(tooLong.errorCode, 'analysis_response_invalid');
  const original = 'Resposta sem JSON.';
  const failed = await prepareScheduledReport(scheduledTopicFixture, { finalAnswer: original }, async () => {
    calls += 1;
    return { finalAnswer: 'Ainda não é JSON.' };
  });
  assert.equal(calls, 1);
  assert.equal(failed.errorCode, 'analysis_response_invalid');
  const stored = JSON.parse(failed.reportText);
  assert.equal(stored.original_response, original);
  assert.equal(stored.correction_response, 'Ainda não é JSON.');
});

test('scheduled report bounds combined original and correction diagnostics to the Gateway contract', async () => {
  const { prepareScheduledReport } = await loadScheduledReportHelpers();
  const original = 'x'.repeat(6000);
  const oversizedCorrection = 'y'.repeat(13000);
  const parsed = await prepareScheduledReport(scheduledTopicFixture, { finalAnswer: original }, async () => ({
    finalAnswer: oversizedCorrection,
  }));
  assert.equal(parsed.errorCode, 'analysis_response_invalid');
  assert.ok(parsed.reportText.length < 20000);
  const stored = JSON.parse(parsed.reportText);
  assert.equal(stored.original_response, original);
  assert.equal(stored.correction_response.length, 12000);
  assert.equal(stored.correction_truncated, true);

  const escaped = await prepareScheduledReport(scheduledTopicFixture, { finalAnswer: '\u0001'.repeat(6000) }, async () => ({
    finalAnswer: '\u0002'.repeat(12000),
  }));
  assert.ok(escaped.reportText.length < 20000, 'JSON escaping must also stay within report_text contract');
  const escapedStored = JSON.parse(escaped.reportText);
  assert.equal(escapedStored.original_truncated, true);
  assert.equal(escapedStored.correction_truncated, true);
});

test('proposal path mapper preserves repository paths for Gateway and standalone PWA files', async () => {
  const source = await readFile(service, 'utf8');
  const start = source.indexOf('// BEGIN workspace-change-parsing');
  const end = source.indexOf('// END workspace-change-parsing');
  assert.ok(start !== -1 && end > start);
  const code = `${source.slice(start, end)}\nexport { parseWorkspaceChanges };`;
  const { parseWorkspaceChanges } = await import(`data:text/javascript;base64,${Buffer.from(code).toString('base64')}`);
  const parsed = parseWorkspaceChanges(' M solarminer-gateway-code02-v0.6.9-candidate/packaging/control\0 M the-solar-miner-pwa-v0.5.7-candidate/index.html\0');
  assert.deepEqual(parsed.map(({ path, workspace_path }) => ({ path, workspace_path })), [
    { path: 'solarminer-gateway-code02-v0.6.9-candidate/packaging/control', workspace_path: 'solarminer-gateway-code02-v0.6.9-candidate/packaging/control' },
    { path: 'the-solar-miner-pwa-v0.5.7-candidate/index.html', workspace_path: 'the-solar-miner-pwa-v0.5.7-candidate/index.html' },
  ]);
  assert.throws(() => parseWorkspaceChanges(' M unapproved-secrets.txt\0'), /workspace_change_path_not_allowed/);
  assert.throws(() => parseWorkspaceChanges(' M the-solar-miner-pwa-v0.5.7-candidate/private-token.txt\0'), /workspace_change_path_not_allowed/);
});

test('repository-relative resolver reaches the monorepo candidate and PWA without escaping the checkout', async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-repository-path-'));
  t.after(() => rm(temp, { recursive: true, force: true }));
  const root = path.join(temp, 'repo');
  const workspace = path.join(root, 'solarminer-gateway-code02-v0.6.9-candidate');
  await mkdir(workspace, { recursive: true });
  const source = await readFile(service, 'utf8');
  const start = source.indexOf('// BEGIN repository-relative-path');
  const end = source.indexOf('// END repository-relative-path');
  assert.ok(start !== -1 && end > start);
  const code = `import { lstat } from 'node:fs/promises';\nimport { isAbsolute, join, relative, resolve, sep } from 'node:path';\nconst developmentWorkspace = ${JSON.stringify(workspace)};\nasync function gitWorkspace() { return { stdout: ${JSON.stringify(root)} + '\\n' }; }\n${source.slice(start, end)}\nexport { repositoryRelativePath };`;
  const { repositoryRelativePath } = await import(`data:text/javascript;base64,${Buffer.from(code).toString('base64')}`);
  const candidate = await repositoryRelativePath('solarminer-gateway-code02-v0.6.9-candidate/packaging/control');
  const standalone = await repositoryRelativePath('the-solar-miner-pwa-v0.5.7-candidate/package.json');
  assert.equal(candidate.target, path.join(root, 'solarminer-gateway-code02-v0.6.9-candidate', 'packaging', 'control'));
  assert.equal(standalone.target, path.join(root, 'the-solar-miner-pwa-v0.5.7-candidate', 'package.json'));
  assert.equal(await repositoryRelativePath('../outside.txt'), null);
});
