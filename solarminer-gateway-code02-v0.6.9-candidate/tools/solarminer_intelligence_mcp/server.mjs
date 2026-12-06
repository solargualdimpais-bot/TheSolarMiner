#!/usr/bin/env node
// Read-only Gateway MCP tools plus a fixed test request delegated to the
// authenticated root broker. This process never talks to devices or runs tests.
import readline from 'node:readline';
import { constants as fsConstants, openSync, readFileSync, fstatSync, closeSync } from 'node:fs';
import { readdir, realpath, lstat } from 'node:fs/promises';
import { resolve, relative, sep, extname } from 'node:path';
import { boundScheduledToolResult, compactScheduledToolResult, isToolAllowedForScheduledTopic,
  MAX_SCHEDULED_SESSION_RESULT_CHARS, MAX_SCHEDULED_TOOL_RESULT_CHARS, toolsForScheduledTopic } from './scheduled-analysis-policy.mjs';

const apiBase = (process.env.SOLARMINER_INTELLIGENCE_URL || 'https://127.0.0.1:8443/api/v1/intelligence').replace(/\/$/, '');
const tokenFile = process.env.SOLARMINER_INTELLIGENCE_TOKEN_FILE || '/usr/share/solarminer/intelligence-mcp/service.token';
const protocolVersion = '2024-11-05';
const scheduledTopicId = process.env.SOLARMINER_INTELLIGENCE_ANALYSIS_TOPIC || '';
let scheduledSessionResultChars = 0;
const installedSourceRoot = process.env.SOLARMINER_GATEWAY_SOURCE_ROOT || '/opt/solarminer/current/usr/share/solarminer/source';
const sourceExtensions = new Set(['.py', '.mjs', '.js', '.json', '.toml', '.service']);
const sourceDirectories = new Set(['src', 'tools', 'packaging']);
const MAX_SOURCE_FILE_BYTES = 5 * 1024 * 1024;
const MAX_SOURCE_CHUNK_BYTES = 1_000;
const MAX_SOURCE_LIST_ITEMS = 160;
const scheduledToolBudget = { history: 0, source_list: 0, source_reads: 0 };

async function sourceTree(action, requestedPath = '', offsetBytes = 0) {
  const root = await realpath(installedSourceRoot);
  const releaseMatch = root.replaceAll('\\', '/').match(/\/opt\/solarminer\/releases\/([^/]+)\/usr\/share\/solarminer\/source$/);
  const releaseMetadata = releaseMatch ? { source_release_version: releaseMatch[1] } : {};
  const cleanPath = String(requestedPath || '').replaceAll('\\', '/');
  if (cleanPath.startsWith('/') || cleanPath.split('/').some(part => !part || part === '.' || part === '..')) {
    throw new Error('source_path_invalid');
  }
  const target = resolve(root, cleanPath);
  const rel = relative(root, target);
  if (rel.startsWith(`..${sep}`) || rel === '..') throw new Error('source_path_outside_gateway');
  const first = cleanPath.split('/')[0];
  if (!sourceDirectories.has(first)) throw new Error('source_path_not_allowlisted');
  const checkNoSymlinks = async filePath => {
    let cursor = root;
    for (const part of relative(root, filePath).split(sep).filter(Boolean)) {
      cursor = resolve(cursor, part);
      const info = await lstat(cursor);
      if (info.isSymbolicLink()) throw new Error('source_symlink_denied');
    }
  };
  await checkNoSymlinks(target);
  if (action === 'read') {
    if (!sourceExtensions.has(extname(target))) throw new Error('source_file_type_denied');
    const info = await lstat(target);
    if (!info.isFile() || info.size > MAX_SOURCE_FILE_BYTES) throw new Error('source_file_size_or_type_denied');
    if (!Number.isSafeInteger(offsetBytes) || offsetBytes < 0 || offsetBytes > info.size) throw new Error('source_offset_invalid');
    const file = readFileSync(target);
    const chunk = file.subarray(offsetBytes, Math.min(info.size, offsetBytes + MAX_SOURCE_CHUNK_BYTES));
    const nextOffset = offsetBytes + chunk.length;
    return { ...releaseMetadata, path: cleanPath, bytes: info.size, offset_bytes: offsetBytes, content: chunk.toString('utf8'),
      truncated: nextOffset < info.size, next_offset_bytes: nextOffset < info.size ? nextOffset : null };
  }
  if (action !== 'list') throw new Error('source_action_invalid');
  const entries = [];
  async function walk(directory, depth = 0) {
    if (depth > 8 || entries.length > MAX_SOURCE_LIST_ITEMS) return;
    for (const item of await readdir(directory, { withFileTypes: true })) {
      const full = resolve(directory, item.name);
      const itemPath = relative(root, full).split(sep).join('/');
      if (item.isSymbolicLink()) continue;
      if (item.isDirectory()) await walk(full, depth + 1);
      else if (item.isFile() && sourceExtensions.has(extname(item.name))) entries.push(itemPath);
      if (entries.length > MAX_SOURCE_LIST_ITEMS) break;
    }
  }
  await walk(target);
  const truncated = entries.length > MAX_SOURCE_LIST_ITEMS;
  return { ...releaseMetadata, path: cleanPath, files: entries.sort().slice(0, MAX_SOURCE_LIST_ITEMS), truncated };
}

function readServiceToken() {
  let fd;
  try {
    fd = openSync(tokenFile, fsConstants.O_RDONLY | (fsConstants.O_NOFOLLOW || 0));
    const stat = fstatSync(fd);
    if (!stat.isFile() || process.platform !== 'win32' &&
        ((process.getuid && stat.uid !== 0 && stat.uid !== process.getuid()) || (stat.mode & 0o037) !== 0)) return '';
    const content = readFileSync(fd, { encoding: 'ascii' });
    const match = /^SOLARMINER_INTELLIGENCE_TOKEN=([A-Za-z0-9_-]{64,128})\n$/.exec(content);
    return match?.[1] || '';
  } catch {
    return '';
  } finally {
    if (fd !== undefined) closeSync(fd);
  }
}

const tools = [
  { name: 'solarminer_snapshot', description: 'Read the current SolarMiner Gateway, Device Engine and Energy Engine snapshot from cached Gateway data. No device communication or control.', inputSchema: { type: 'object', properties: { history_hours: { type: 'integer', minimum: 1, maximum: 168, default: 24 } } } },
  { name: 'solarminer_device_readings', description: 'Read cached Tuya and Shelly readings, communication latency and measurement validity from the Gateway Device Engine.', inputSchema: { type: 'object', properties: {}, additionalProperties: false } },
  { name: 'solarminer_energy_status', description: 'Read the existing SolarMiner Energy Engine status and recent summary.', inputSchema: { type: 'object', properties: { history_hours: { type: 'integer', minimum: 1, maximum: 168, default: 24 } } } },
  { name: 'solarminer_recent_events', description: 'Read recent sanitized Gateway audit events and smart-device events.', inputSchema: { type: 'object', properties: {}, additionalProperties: false } },
  { name: 'solarminer_gateway_diagnostics', description: 'Read bounded, sanitized application errors and allowlisted Gateway service journals. Does not run commands.', inputSchema: { type: 'object', properties: { limit: { type: 'integer', minimum: 1, maximum: 200, default: 100 } } } },
  { name: 'solarminer_github_diagnostics', description: 'Read recent sanitized issues from the already-configured private SolarMiner diagnostics repository. Never receives the GitHub token.', inputSchema: { type: 'object', properties: { limit: { type: 'integer', minimum: 1, maximum: 20, default: 10 } } } },
  { name: 'solarminer_equipment_inventory', description: 'Read cached inventory for all Gateway-known equipment, including safe MAC/private IP, product identity and confirmation state. Does not scan the LAN.', inputSchema: { type: 'object', properties: {}, additionalProperties: false } },
  { name: 'solarminer_dps_assessment', description: 'Read the saved Tuya DPS interpretations, unknown assignments, confidence and mapping conflicts. Reference data is not treated as confirmed truth.', inputSchema: { type: 'object', properties: {}, additionalProperties: false } },
  { name: 'solarminer_energy_forecast_evaluation', description: 'Read the existing Energy Engine forecast, production/consumption history, calibration and error metrics for evaluation; never changes the algorithm.', inputSchema: { type: 'object', properties: { history_hours: { type: 'integer', minimum: 1, maximum: 168, default: 168 } } } },
  { name: 'solarminer_update_outcomes', description: 'Read bounded update attempts, activation failures and rollback diagnostics from persisted Gateway records.', inputSchema: { type: 'object', properties: {}, additionalProperties: false } },
  { name: 'solarminer_device_response_history', description: 'Read cached device state changes and confirmed/unconfirmed command outcomes to compare requested inputs with observed responses.', inputSchema: { type: 'object', properties: {}, additionalProperties: false } },
  { name: 'solarminer_source_code', description: 'Read-only access to the exact source snapshot shipped with the installed Gateway release. Only list/read files under src, tools or packaging; large files are returned in bounded chunks using offset_bytes. No writes or commands.', inputSchema: { type: 'object', properties: { action: { type: 'string', enum: ['list', 'read'] }, path: { type: 'string', maxLength: 240 }, offset_bytes: { type: 'integer', minimum: 0 } }, required: ['action', 'path'], additionalProperties: false } },
  { name: 'solarminer_topic_history', description: 'Read up to seven days of persisted Gateway history for the scheduled topic. Device events, audit and automation records are queried from the Gateway data database; energy history uses the Energy Engine. Counts are bounded and the response states its coverage.', inputSchema: { type: 'object', properties: { history_hours: { type: 'integer', minimum: 1, maximum: 168, default: 168 } }, additionalProperties: false } },
  { name: 'solarminer_validate_intelligence_workspace', description: 'Run a fixed regression suite in the isolated checkout. Use intelligence for the MCP/agent tests and gateway-python for the complete Gateway Python regression suite. Arbitrary commands and paths are not accepted.', inputSchema: { type: 'object', properties: { suite: { type: 'string', enum: ['intelligence', 'gateway-python'] } }, required: ['suite'], additionalProperties: false } },
];
const exposedTools = toolsForScheduledTopic(scheduledTopicId, tools);

async function readGateway(path) {
  const token = readServiceToken();
  if (!token) throw new Error('intelligence_service_credential_missing');
  const response = await fetch(`${apiBase}${path}`, {
    headers: { Authorization: `Bearer ${token}`, Accept: 'application/json' },
    signal: AbortSignal.timeout(8000),
  });
  if (!response.ok) throw new Error(`gateway_read_failed_${response.status}`);
  return response.json();
}

async function auditAgentEvent(event, tool) {
  const token = readServiceToken();
  if (!token) return false;
  try {
    const response = await fetch(`${apiBase}/agent-events`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({ event, tool }),
      signal: AbortSignal.timeout(5000),
    });
    return response.ok;
  } catch { return false; }
}

async function validateIntelligenceWorkspace(args) {
  if (!['intelligence', 'gateway-python'].includes(args?.suite)) throw new Error('validation_suite_not_allowed');
  const token = readServiceToken();
  if (!token) throw new Error('intelligence_service_credential_missing');
  const response = await fetch(`${apiBase}/workspace-tests`, {
    method: 'POST',
    headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify({ suite: args.suite }),
    signal: AbortSignal.timeout(640000),
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok || !payload || !['passed', 'failed'].includes(payload.status)) {
    const reason = typeof payload?.detail === 'string' ? payload.detail : `workspace_validation_failed_${response.status}`;
    throw new Error(reason.slice(0, 120));
  }
  return payload;
}

function result(value, toolName = '') {
  const compacted = compactScheduledToolResult(scheduledTopicId, toolName, value);
  const remaining = MAX_SCHEDULED_SESSION_RESULT_CHARS - scheduledSessionResultChars;
  const bounded = !scheduledTopicId ? compacted : remaining < 1000
    ? { analysis_input_compaction: { output_was_truncated: true, context_budget_exhausted: true,
        session_character_limit: MAX_SCHEDULED_SESSION_RESULT_CHARS } }
    : boundScheduledToolResult(compacted, Math.min(MAX_SCHEDULED_TOOL_RESULT_CHARS, remaining));
  const contentText = JSON.stringify(bounded);
  if (scheduledTopicId) scheduledSessionResultChars += contentText.length;
  return { content: [{ type: 'text', text: contentText }], structuredContent: bounded };
}

async function dispatch(message) {
  const { id, method, params = {} } = message;
  if (method === 'initialize') return { jsonrpc: '2.0', id, result: {
    protocolVersion: params.protocolVersion || protocolVersion,
    capabilities: { tools: {} }, serverInfo: { name: 'solarminer-intelligence', version: '0.1.0' },
  } };
  if (method === 'notifications/initialized' || method === 'notifications/cancelled') return null;
  if (method === 'ping') return { jsonrpc: '2.0', id, result: {} };
  if (method === 'tools/list') return { jsonrpc: '2.0', id, result: { tools: exposedTools } };
  if (method === 'tools/call') {
    const name = params.name;
    if (!isToolAllowedForScheduledTopic(scheduledTopicId, name) || !tools.some(tool => tool.name === name)) {
      return { jsonrpc: '2.0', id, error: { code: -32602, message: scheduledTopicId ? 'tool_not_allowed_for_analysis_topic' : 'unknown_tool' } };
    }
    try {
      const args = params.arguments || {};
      if (scheduledTopicId) {
        let budgetKey = '';
        if (name === 'solarminer_topic_history') budgetKey = 'history';
        else if (name === 'solarminer_source_code' && args.action === 'list') budgetKey = 'source_list';
        else if (name === 'solarminer_source_code' && args.action === 'read') budgetKey = 'source_reads';
        const maximum = { history: 1, source_list: 1, source_reads: 2 }[budgetKey];
        if (budgetKey && scheduledToolBudget[budgetKey] >= maximum) {
          return { jsonrpc: '2.0', id, result: result({ status: 'tool_call_budget_exhausted',
            tool: name, action: args.action || null, allowed_calls: maximum,
            explanation: 'This scheduled evaluation has reached its evidence-call limit. Use the evidence already returned and report any remaining uncertainty.' }) };
        }
        if (budgetKey) scheduledToolBudget[budgetKey] += 1;
      }
      if (name === 'solarminer_gateway_diagnostics') {
        const limit = scheduledTopicId ? 20 : (args.limit || 100);
        return { jsonrpc: '2.0', id, result: result(await readGateway(`/diagnostics?limit=${encodeURIComponent(limit)}`), name) };
      }
      if (name === 'solarminer_github_diagnostics') {
        const limit = scheduledTopicId ? 3 : (args.limit || 10);
        return { jsonrpc: '2.0', id, result: result(await readGateway(`/github-reports?limit=${encodeURIComponent(limit)}`), name) };
      }
      if (name === 'solarminer_validate_intelligence_workspace') {
        return { jsonrpc: '2.0', id, result: result(await validateIntelligenceWorkspace(args)) };
      }
      if (name === 'solarminer_source_code') {
        const snapshot = await readGateway('/snapshot?history_hours=1');
        const source = await sourceTree(args.action, args.path, args.offset_bytes ?? 0);
        if (source.source_release_version && snapshot.gateway?.package_version &&
            source.source_release_version !== snapshot.gateway.package_version) throw new Error('source_release_version_mismatch');
        return { jsonrpc: '2.0', id, result: result({ gateway_version: snapshot.gateway?.version,
          package_version: snapshot.gateway?.package_version, source_root: 'installed_gateway_release', ...source }, name) };
      }
      if (name === 'solarminer_topic_history') {
        if (!scheduledTopicId || !['readings', 'solar_forecast', 'gateway_communication', 'automations', 'software_quality', 'surplus_management'].includes(scheduledTopicId)) {
          throw new Error('topic_history_requires_scheduled_topic');
        }
        const historyHours = Number.isInteger(args.history_hours) ? args.history_hours : 168;
        if (historyHours < 1 || historyHours > 168) throw new Error('history_hours_must_be_1_to_168');
        const snapshot = await readGateway(`/snapshot?history_hours=${encodeURIComponent(historyHours)}`);
        const includeDiagnostics = ['gateway_communication', 'automations', 'software_quality'].includes(scheduledTopicId);
        const diagnostics = includeDiagnostics
          ? await readGateway(`/diagnostics?limit=200`).catch(error => ({ state: 'unavailable', reason: String(error?.message || 'diagnostics_unavailable').slice(0, 120) }))
          : null;
        const topicData = scheduledTopicId === 'readings'
          ? { device_engine: snapshot.device_engine, recent_device_events: snapshot.recent_device_events,
              history_window: snapshot.history_window }
          : scheduledTopicId === 'solar_forecast' || scheduledTopicId === 'surplus_management'
            ? { energy_engine: snapshot.energy_engine }
            : scheduledTopicId === 'gateway_communication'
              ? { device_engine: snapshot.device_engine, recent_device_events: snapshot.recent_device_events, diagnostics }
              : scheduledTopicId === 'automations'
              ? { recent_device_events: snapshot.recent_device_events, automation_history: snapshot.automation_history,
                  history_window: snapshot.history_window, diagnostics }
                : { diagnostics, update_history: snapshot.update_history, recent_audit: snapshot.recent_audit,
                    history_window: snapshot.history_window };
        return { jsonrpc: '2.0', id, result: result({ topic_id: scheduledTopicId,
          history_hours: historyHours, gateway_version: snapshot.gateway?.version,
          package_version: snapshot.gateway?.package_version, collected_at: new Date().toISOString(),
          source_semantics: snapshot.source_semantics, history_window: snapshot.history_window,
          ...topicData }, name) };
      }
      const defaultHistoryHours = name === 'solarminer_energy_forecast_evaluation' ? 168 : 24;
      const historyHours = Number.isInteger(args.history_hours) ? args.history_hours : defaultHistoryHours;
      const snapshot = await readGateway(`/snapshot?history_hours=${encodeURIComponent(historyHours)}`);
      if (name === 'solarminer_device_readings') return { jsonrpc: '2.0', id, result: result(snapshot.device_engine, name) };
      if (name === 'solarminer_energy_status') return { jsonrpc: '2.0', id, result: result(snapshot.energy_engine, name) };
      if (name === 'solarminer_recent_events') return { jsonrpc: '2.0', id, result: result({ audit: snapshot.recent_audit, device_events: snapshot.recent_device_events }, name) };
      if (name === 'solarminer_equipment_inventory') return { jsonrpc: '2.0', id, result: result(snapshot.device_inventory, name) };
      if (name === 'solarminer_dps_assessment') return { jsonrpc: '2.0', id, result: result(snapshot.tuya_dps_knowledge, name) };
      if (name === 'solarminer_energy_forecast_evaluation') return { jsonrpc: '2.0', id, result: result(snapshot.energy_engine, name) };
      if (name === 'solarminer_update_outcomes') return { jsonrpc: '2.0', id, result: result(snapshot.update_history, name) };
      if (name === 'solarminer_device_response_history') return { jsonrpc: '2.0', id, result: result(snapshot.recent_device_events, name) };
      return { jsonrpc: '2.0', id, result: result(snapshot, name) };
    } catch (error) {
      return { jsonrpc: '2.0', id, result: { isError: true, content: [{ type: 'text', text: String(error?.message || 'gateway_unavailable') }] } };
    }
  }
  if (id === undefined) return null;
  return { jsonrpc: '2.0', id, error: { code: -32601, message: 'method_not_found' } };
}

const input = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const line of input) {
  if (!line.trim()) continue;
  let message;
  try {
    message = JSON.parse(line);
    const response = await dispatch(message);
    if (response) process.stdout.write(`${JSON.stringify(response)}\n`);
  } catch {
    process.stdout.write(`${JSON.stringify({ jsonrpc: '2.0', id: message?.id ?? null, error: { code: -32700, message: 'parse_error' } })}\n`);
  }
}
