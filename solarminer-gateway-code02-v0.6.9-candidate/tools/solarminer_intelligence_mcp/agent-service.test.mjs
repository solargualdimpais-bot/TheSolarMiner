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
  yield { type: 'assistant', message: { content: [{ type: 'tool_use', name: 'mcp__solarminer__solarminer_snapshot' }] } };
  yield { type: 'user', message: { content: [
    { type: 'tool_result', content: 'snapshot' },
    { type: 'tool_result', content: 'unavailable', is_error: true },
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
  await writeFile(path.join(workspace, 'src', 'engine.py'), 'def calculate(): return 1\n');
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
    workspaceTests: await options.canUseTool('mcp__solarminer__solarminer_validate_intelligence_workspace', { suite: 'intelligence' }),
    existingTestEdit: await options.canUseTool('Edit', { file_path: root + '/tests/test_existing.py' }),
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
  assert.deepEqual(report.workspaceTests, { behavior: 'allow' });
  assert.equal(report.existingTestEdit.behavior, 'deny');
  assert.equal(report.traversal.behavior, 'deny');
  assert.equal(report.shell.behavior, 'deny');
  assert.deepEqual(report.mcpRead, { behavior: 'allow' });
  assert.equal(auditRequests.length, 5);
  assert.deepEqual(auditRequests.map(item => item.tool), ['Edit', 'Write', 'Edit', 'Edit', 'Bash']);
  assert.deepEqual(auditRequests.map(item => item.event), [
    'workspace_file_edit', 'workspace_file_write', 'tool_denied', 'tool_denied', 'tool_denied',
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
