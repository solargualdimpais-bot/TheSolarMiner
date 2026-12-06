import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, rm, writeFile, chmod } from 'node:fs/promises';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { MAX_SCHEDULED_SESSION_RESULT_CHARS } from './scheduled-analysis-policy.mjs';

const server = fileURLToPath(new URL('./server.mjs', import.meta.url));

async function run(messages, env = {}) {
  const child = spawn(process.execPath, [server], { env: { ...process.env, ...env }, stdio: ['pipe', 'pipe', 'pipe'] });
  const chunks = [];
  child.stdout.on('data', data => chunks.push(data));
  child.stdin.write(messages.map(message => JSON.stringify(message)).join('\n') + '\n');
  child.stdin.end();
  await once(child, 'close');
  return Buffer.concat(chunks).toString('utf8').trim().split('\n').filter(Boolean).map(line => JSON.parse(line));
}

test('MCP initialization identifies the SolarMiner Intelligence server', async () => {
  const responses = await run([
    { jsonrpc: '2.0', id: 1, method: 'initialize', params: { protocolVersion: '2024-11-05' } },
  ]);
  assert.equal(responses[0].result.serverInfo.name, 'solarminer-intelligence');
});

test('MCP lists read-only SolarMiner, diagnostics and private GitHub report tools without a Gateway connection', async () => {
  const responses = await run([{ jsonrpc: '2.0', id: 2, method: 'tools/list' }]);
  assert.deepEqual(responses[0].result.tools.map(tool => tool.name), [
    'solarminer_snapshot', 'solarminer_device_readings', 'solarminer_energy_status', 'solarminer_recent_events',
    'solarminer_gateway_diagnostics', 'solarminer_github_diagnostics', 'solarminer_equipment_inventory',
    'solarminer_dps_assessment', 'solarminer_energy_forecast_evaluation', 'solarminer_update_outcomes',
    'solarminer_device_response_history', 'solarminer_source_code', 'solarminer_topic_history',
    'solarminer_validate_intelligence_workspace',
  ]);
});

test('scheduled MCP sessions expose only their topic tools and reject other topics read-only', async () => {
  const responses = await run([
    { jsonrpc: '2.0', id: 1, method: 'tools/list' },
    { jsonrpc: '2.0', id: 2, method: 'tools/call', params: {
      name: 'solarminer_gateway_diagnostics', arguments: { limit: 200 },
    } },
  ], { SOLARMINER_INTELLIGENCE_ANALYSIS_TOPIC: 'readings' });
  assert.deepEqual(responses[0].result.tools.map(tool => tool.name),
    ['solarminer_source_code', 'solarminer_topic_history']);
  assert.equal(responses[1].error.message, 'tool_not_allowed_for_analysis_topic');
});

test('scheduled topic history requests the chosen seven-day window and returns source timestamps', async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-topic-history-'));
  const tokenFile = path.join(temp, 'service.token');
  const token = 'c'.repeat(72);
  const requests = [];
  const gateway = http.createServer(async (request, response) => {
    assert.equal(request.headers.authorization, `Bearer ${token}`);
    requests.push(request.url);
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(JSON.stringify({ gateway: { version: '0.6.303', package_version: '0.6.303' },
      source_semantics: { marker: 'persistent_data_partition' },
      history_window: { hours: 168, since: '2026-11-27T00:00:00Z' },
      energy_engine: { history: { production: [1, 2] }, forecast: { solar_expected: { hourly_values: [3] } } } }));
  });
  gateway.listen(0, '127.0.0.1');
  await once(gateway, 'listening');
  await writeFile(tokenFile, `SOLARMINER_INTELLIGENCE_TOKEN=${token}\n`, { mode: 0o600 });
  t.after(async () => { gateway.close(); await rm(temp, { recursive: true, force: true }); });
  const responses = await run([{ jsonrpc: '2.0', id: 1, method: 'tools/call', params: {
    name: 'solarminer_topic_history', arguments: { history_hours: 168 },
  } }, { jsonrpc: '2.0', id: 2, method: 'tools/call', params: {
    name: 'solarminer_topic_history', arguments: { history_hours: 168 },
  } }], { SOLARMINER_INTELLIGENCE_ANALYSIS_TOPIC: 'solar_forecast',
    SOLARMINER_INTELLIGENCE_TOKEN_FILE: tokenFile,
    SOLARMINER_INTELLIGENCE_URL: `http://127.0.0.1:${gateway.address().port}/api/v1/intelligence` });
  assert.deepEqual(requests, ['/api/v1/intelligence/snapshot?history_hours=168']);
  assert.equal(responses[0].result.structuredContent.history_hours, 168);
  assert.equal(responses[0].result.structuredContent.energy_engine.history.production.length, 2);
  assert.equal(responses[0].result.structuredContent.history_window.since, '2026-11-27T00:00:00Z');
  assert.equal(responses[1].result.structuredContent.status, 'tool_call_budget_exhausted');
  assert.equal(requests.length, 1, 'the seven-day history is read only once per scheduled run');
});

test('topic history is unavailable in interactive mode and rejects out-of-range windows', async () => {
  const interactive = await run([{ jsonrpc: '2.0', id: 1, method: 'tools/call', params: {
    name: 'solarminer_topic_history', arguments: { history_hours: 168 },
  } }]);
  assert.equal(interactive[0].result.isError, true);
  assert.equal(interactive[0].result.content[0].text, 'topic_history_requires_scheduled_topic');
  const scheduled = await run([{ jsonrpc: '2.0', id: 2, method: 'tools/call', params: {
    name: 'solarminer_topic_history', arguments: { history_hours: 169 },
  } }], { SOLARMINER_INTELLIGENCE_ANALYSIS_TOPIC: 'readings' });
  assert.equal(scheduled[0].result.isError, true);
  assert.equal(scheduled[0].result.content[0].text, 'history_hours_must_be_1_to_168');
});

test('source reader returns bounded chunks from an allowlisted installed tree', async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-source-tree-'));
  const tokenFile = path.join(temp, 'service.token');
  const sourceRoot = path.join(temp, 'source');
  const file = path.join(sourceRoot, 'src', 'solarminer_gateway', 'app.py');
  const token = 'd'.repeat(72);
  const requests = [];
  await import('node:fs/promises').then(({ mkdir }) => mkdir(path.dirname(file), { recursive: true }));
  await writeFile(file, `# installed source\n${'x'.repeat(60_000)}`);
  await writeFile(tokenFile, `SOLARMINER_INTELLIGENCE_TOKEN=${token}\n`, { mode: 0o600 });
  const gateway = http.createServer((request, response) => {
    assert.equal(request.headers.authorization, `Bearer ${token}`);
    requests.push(request.url);
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end('{"gateway":{"version":"0.6.303","package_version":"0.6.303"}}');
  });
  gateway.listen(0, '127.0.0.1');
  await once(gateway, 'listening');
  t.after(async () => { gateway.close(); await rm(temp, { recursive: true, force: true }); });
  const responses = await run([
    { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'solarminer_source_code', arguments: {
      action: 'read', path: 'src/solarminer_gateway/app.py', offset_bytes: 0,
    } } },
    { jsonrpc: '2.0', id: 2, method: 'tools/call', params: { name: 'solarminer_source_code', arguments: {
      action: 'read', path: 'src/solarminer_gateway/app.py', offset_bytes: 52_019,
    } } },
    { jsonrpc: '2.0', id: 3, method: 'tools/call', params: { name: 'solarminer_source_code', arguments: {
      action: 'read', path: 'src/solarminer_gateway/app.py', offset_bytes: 53_019,
    } } },
  ], { SOLARMINER_GATEWAY_SOURCE_ROOT: sourceRoot, SOLARMINER_INTELLIGENCE_TOKEN_FILE: tokenFile,
    SOLARMINER_INTELLIGENCE_ANALYSIS_TOPIC: 'solar_forecast',
    SOLARMINER_INTELLIGENCE_URL: `http://127.0.0.1:${gateway.address().port}/api/v1/intelligence` });
  assert.equal(responses[0].result.structuredContent.content.length, 1_000);
  assert.equal(responses[0].result.structuredContent.truncated, true);
  assert.equal(responses[0].result.structuredContent.next_offset_bytes, 1_000);
  assert.equal(responses[1].result.structuredContent.offset_bytes, 52_019);
  assert.equal(responses[1].result.structuredContent.truncated, true);
  assert.equal(responses[2].result.structuredContent.status, 'tool_call_budget_exhausted');
  assert.equal(requests.length, 2, 'code reads stop after two bounded source chunks');
  assert.ok(responses.reduce((total, response) => total + response.result.content[0].text.length, 0) <= MAX_SCHEDULED_SESSION_RESULT_CHARS,
    `all scheduled tool results in one MCP session must share a total character budget: ${responses.map(response => response.result.content[0].text.length).join(',')}`);
  assert.equal(responses[1].result.structuredContent.analysis_input_compaction.output_was_truncated, false);
});

test('workspace validation accepts only a fixed suite and delegates execution to the isolated root broker', async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-workspace-validation-'));
  const tokenFile = path.join(temp, 'service.token');
  const token = 'b'.repeat(72);
  const auditRequests = [];
  const auditServer = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    assert.equal(request.headers.authorization, `Bearer ${token}`);
    auditRequests.push({ method: request.method, url: request.url, body: JSON.parse(Buffer.concat(chunks).toString('utf8')) });
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(JSON.stringify({ status: 'passed', suite: 'intelligence', exit_code: 0,
      isolation: 'separate_uid_private_network_read_only_snapshot', output: 'tests 2\npass 2\nfail 0' }));
  });
  auditServer.listen(0, '127.0.0.1');
  await once(auditServer, 'listening');
  await writeFile(tokenFile, `SOLARMINER_INTELLIGENCE_TOKEN=${token}\n`, { mode: 0o600 });
  await chmod(tokenFile, 0o600);
  t.after(async () => { auditServer.close(); await rm(temp, { recursive: true, force: true }); });
  const responses = await run([
    { jsonrpc: '2.0', id: 10, method: 'tools/call', params: {
      name: 'solarminer_validate_intelligence_workspace', arguments: { suite: 'intelligence' },
    } },
    { jsonrpc: '2.0', id: 11, method: 'tools/call', params: {
      name: 'solarminer_validate_intelligence_workspace', arguments: { suite: 'arbitrary', command: 'whoami' },
    } },
  ], { SOLARMINER_INTELLIGENCE_TOKEN_FILE: tokenFile,
    SOLARMINER_INTELLIGENCE_URL: `http://127.0.0.1:${auditServer.address().port}/api/v1/intelligence` });
  assert.equal(responses[0].result.structuredContent.status, 'passed');
  assert.equal(responses[0].result.structuredContent.isolation, 'separate_uid_private_network_read_only_snapshot');
  assert.match(responses[0].result.structuredContent.output, /tests 2/);
  assert.equal(responses[1].result.isError, true);
  assert.equal(responses[1].result.content[0].text, 'validation_suite_not_allowed');
  assert.deepEqual(auditRequests, [{ method: 'POST', url: '/api/v1/intelligence/workspace-tests', body: { suite: 'intelligence' } }]);
});

test('MCP tool call fails closed when the service credential is missing', async () => {
  const responses = await run([{ jsonrpc: '2.0', id: 3, method: 'tools/call', params: { name: 'solarminer_snapshot', arguments: {} } }], {
    SOLARMINER_INTELLIGENCE_TOKEN: '',
  });
  assert.equal(responses[0].result.isError, true);
  assert.equal(responses[0].result.content[0].text, 'intelligence_service_credential_missing');
});

test('MCP reads its service credential from a protected file and never from environment or argv',
  { skip: Boolean(process.getuid && process.getuid() !== 0) }, async t => {
  const temp = await mkdtemp(path.join(os.tmpdir(), 'solarminer-mcp-'));
  const tokenFile = path.join(temp, 'service.token');
  const token = 'a'.repeat(72);
  await writeFile(tokenFile, `SOLARMINER_INTELLIGENCE_TOKEN=${token}\n`, { mode: 0o600 });
  await chmod(tokenFile, 0o600);
  const server = http.createServer((request, response) => {
    assert.equal(request.headers.authorization, `Bearer ${token}`);
    assert.equal(request.url, '/api/v1/intelligence/snapshot?history_hours=24');
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end('{"gateway":{"status":"ok"}}');
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(async () => { server.close(); await rm(temp, { recursive: true, force: true }); });
  const port = server.address().port;
  const child = spawn(process.execPath, [serverFileForTest()], {
    env: { ...process.env, SOLARMINER_INTELLIGENCE_TOKEN: '', SOLARMINER_INTELLIGENCE_TOKEN_FILE: tokenFile,
      SOLARMINER_INTELLIGENCE_URL: `http://127.0.0.1:${port}/api/v1/intelligence` },
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  const chunks = [];
  child.stdout.on('data', data => chunks.push(data));
  child.stdin.end(`${JSON.stringify({ jsonrpc: '2.0', id: 7, method: 'tools/call', params: { name: 'solarminer_snapshot', arguments: {} } })}\n`);
  await once(child, 'close');
  const response = JSON.parse(Buffer.concat(chunks).toString('utf8').trim());
  assert.equal(response.result?.structuredContent?.gateway?.status, 'ok', JSON.stringify(response));
});

function serverFileForTest() {
  return fileURLToPath(new URL('./server.mjs', import.meta.url));
}
