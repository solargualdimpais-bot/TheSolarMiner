import http from 'node:http';
import { lstat, mkdir, open, readdir, readFile, rename, stat, unlink, writeFile } from 'node:fs/promises';
import { dirname, isAbsolute, join, relative, resolve, sep } from 'node:path';
import { createHash, randomUUID } from 'node:crypto';
import { execFile as execFileCallback } from 'node:child_process';
import { promisify } from 'node:util';
import { pathToFileURL } from 'node:url';
import { installOpenClaudeErrorHook, setIntelligenceDiagnosticContext, writeIntelligenceDiagnostic,
  sanitizeSdkError } from './sdk-diagnostics.mjs';
import { analysisToolRestrictions } from './scheduled-analysis-policy.mjs';

const sdkPath = process.env.SOLARMINER_OPENCLAUDE_SDK || '/opt/solarminer/intelligence/app/node_modules/@twigpine/openclaude/dist/sdk.mjs';
const { query } = await import(pathToFileURL(sdkPath).href);
const execFile = promisify(execFileCallback);
installOpenClaudeErrorHook();

const host = '127.0.0.1';
const port = Number(process.env.SOLARMINER_INTELLIGENCE_PORT || 8765);
const cwd = process.env.SOLARMINER_INTELLIGENCE_STATE || '/var/lib/solarminer-intelligence/work';
const developmentWorkspace = resolve(process.env.SOLARMINER_INTELLIGENCE_DEV_WORKSPACE || join(cwd, 'source/solarminer-gateway-code02-v0.6.9-candidate'));
const base = process.env.SOLARMINER_INTELLIGENCE_URL || 'https://localhost:8443/api/v1/intelligence';
const allowedTools = new Set([
  'mcp__solarminer__solarminer_snapshot',
  'mcp__solarminer__solarminer_device_readings',
  'mcp__solarminer__solarminer_energy_status',
  'mcp__solarminer__solarminer_recent_events',
  'mcp__solarminer__solarminer_gateway_diagnostics',
  'mcp__solarminer__solarminer_github_diagnostics',
  'mcp__solarminer__solarminer_equipment_inventory',
  'mcp__solarminer__solarminer_dps_assessment',
  'mcp__solarminer__solarminer_energy_forecast_evaluation',
  'mcp__solarminer__solarminer_update_outcomes',
  'mcp__solarminer__solarminer_device_response_history',
  'mcp__solarminer__solarminer_source_code',
  'mcp__solarminer__solarminer_topic_history',
]);
const developmentValidationTool = 'mcp__solarminer__solarminer_validate_intelligence_workspace';
const developmentFileTools = new Set(['Read', 'Edit', 'Write', 'Glob', 'Grep']);
const TRACE_CONTENT_PREVIEWS = process.env.SOLARMINER_INTELLIGENCE_TRACE_CONTENT === '1';
let active = false;
let activeDiagnosticId = null;
let requestCount = 0;
let windowStartedAt = Date.now();
const requestDiagnostics = new Map();

function appendRequestDiagnosticEvent(requestId, event, details = {}) {
  const entry = typeof requestId === 'string' ? requestDiagnostics.get(requestId) : null;
  if (!entry) return;
  const safeEvent = /^[a-z0-9_]{1,48}$/.test(event) ? event : 'unknown_event';
  const safeDetails = {};
  for (const [key, value] of Object.entries(details)) {
    if (!['sdk_type', 'sdk_subtype', 'provider_endpoint', 'http_status', 'latency_ms', 'content_type',
      'text_blocks', 'text_chars', 'content_block_types', 'tool_uses', 'tool_results', 'stop_reason',
      'duration_ms', 'duration_api_ms', 'error_type', 'error_code', 'stream_bytes', 'stream_chunks',
      'first_byte_ms', 'reasoning_chars', 'provider_done', 'timeout_ms', 'content_preview', 'tool_name', 'tool_error'].includes(key)) continue;
    if (key === 'content_preview' && typeof value === 'string' && TRACE_CONTENT_PREVIEWS) safeDetails[key] = sanitizeSdkError(value).message.replace(/[\u0000-\u001f\u007f]+/g, ' ').slice(0, 240);
    else if (['provider_done', 'tool_error'].includes(key) && typeof value === 'boolean') safeDetails[key] = value;
    else if (typeof value === 'string') safeDetails[key] = value.replace(/[^a-zA-Z0-9_./;=+-]/g, '').slice(0, 96);
    else if (Number.isFinite(value)) safeDetails[key] = Math.max(0, Math.min(key === 'stream_bytes' ? 1000000000 : key === 'stream_chunks' ? 1000000 : 3600000, Math.floor(value)));
    else if (Array.isArray(value)) safeDetails[key] = value.filter(item => typeof item === 'string' && /^[a-z_]{1,32}$/.test(item)).slice(0, 16);
  }
  const record = { elapsed_ms: Math.max(0, Date.now() - entry.startedAt), event: safeEvent, ...safeDetails };
  entry.events.push(record);
  if (entry.events.length > 64) entry.events.splice(0, entry.events.length - 64);
  entry.updatedAt = Date.now();
  console.info(JSON.stringify({ event: 'intelligence_trace', diagnostic_id: requestId, ...record }));
}

function providerMessagePreview(body) {
  if (typeof body !== 'string' || body.length > 8_000_000) return '';
  try {
    const messages = JSON.parse(body)?.messages;
    if (!Array.isArray(messages)) return '';
    return messages.filter(message => ['user', 'assistant'].includes(message?.role)).slice(-2).map(message => {
      const content = typeof message.content === 'string' ? message.content
        : Array.isArray(message.content) ? message.content.filter(block => block?.type === 'text' && typeof block.text === 'string').map(block => block.text).join(' ')
          : '';
      return content ? `${message.role}: ${sanitizeSdkError(content).message.replace(/[\r\n\t]+/g, ' ').slice(0, 180)}` : '';
    }).filter(Boolean).join(' | ').slice(0, 420);
  } catch { return ''; }
}

async function providerRequestPreview(input, init) {
  let body = init?.body;
  if (typeof body !== 'string' && input instanceof Request && TRACE_CONTENT_PREVIEWS) {
    try { body = await input.clone().text(); } catch { return ''; }
  }
  return providerMessagePreview(body);
}

function providerStreamText(line, endpoint) {
  try {
    const raw = endpoint === '/api/chat' ? line : line.startsWith('data: ') ? line.slice(6) : '';
    if (!raw || raw === '[DONE]') return '';
    const data = JSON.parse(raw);
    if (endpoint === '/api/chat') return typeof data?.message?.content === 'string' ? data.message.content : '';
    return (data?.choices || []).map(choice => choice?.delta?.content).filter(value => typeof value === 'string').join('');
  } catch { return ''; }
}

function providerStreamReasoningChars(line, endpoint) {
  try {
    const raw = endpoint === '/api/chat' ? line : line.startsWith('data: ') ? line.slice(6) : '';
    if (!raw || raw === '[DONE]') return 0;
    const data = JSON.parse(raw);
    if (endpoint === '/api/chat') return typeof data?.message?.thinking === 'string' ? data.message.thinking.length : 0;
    return (data?.choices || []).reduce((sum, choice) => sum + (typeof choice?.delta?.reasoning_content === 'string' ? choice.delta.reasoning_content.length : 0), 0);
  } catch { return 0; }
}

function providerStreamCompletion(line, endpoint) {
  try {
    const raw = endpoint === '/api/chat' ? line : line.startsWith('data: ') ? line.slice(6) : '';
    if (!raw || raw === '[DONE]') return { done: raw === '[DONE]' };
    const data = JSON.parse(raw);
    if (endpoint === '/api/chat') return {
      ...(data?.done === true ? { done: true } : {}),
      ...(typeof data?.done_reason === 'string' ? { finishReason: data.done_reason } : {}),
    };
    const choice = data?.choices?.[0];
    return { ...(choice?.finish_reason !== undefined ? { finishReason: choice.finish_reason } : {}) };
  } catch { return {}; }
}

function updateRequestDiagnostic(requestId, { stage, state = 'in_progress', errorType = null, errorCode = null,
  errorMessage = null, timeoutMs = null, providerHttpStatus = null, providerEndpoint = null, providerRequestMs = null,
  providerContentType = null, providerContentChars = null, providerFinishReason = null, providerDone = null } = {}) {
  if (typeof requestId !== 'string' || !/^[0-9a-f-]{36}$/i.test(requestId)) return;
  const now = Date.now();
  for (const [key, value] of requestDiagnostics) {
    if (now - value.updatedAt > 10 * 60 * 1000) requestDiagnostics.delete(key);
  }
  let entry = requestDiagnostics.get(requestId);
  if (!entry) {
    entry = { request_id: requestId, state: 'in_progress', stage: 'agent_received', startedAt: now,
      stageStartedAt: now, updatedAt: now, steps: [], mcp_tool_calls: 0, mcp_tool_results: 0,
      mcp_tool_failures: 0, sdk_messages: 0, sdk_assistant_messages: 0, sdk_assistant_text_blocks: 0,
      sdk_assistant_text_chars: 0, sdk_non_assistant_text_blocks: 0, sdk_event_types: {}, events: [], provider: 'ollama' };
    requestDiagnostics.set(requestId, entry);
  }
  if (stage && stage !== entry.stage) {
    entry.steps.push({ stage: entry.stage,
      duration_ms: Math.max(0, now - entry.stageStartedAt) });
    entry.stage = stage;
    entry.stageStartedAt = now;
  }
  entry.state = state;
  if (errorType) entry.error_type = String(errorType).slice(0, 64);
  if (errorCode && /^[A-Z0-9_]{1,32}$/.test(errorCode)) entry.error_code = errorCode;
  if (typeof errorMessage === 'string' && errorMessage) entry.error_message = sanitizeSdkError(errorMessage).message;
  if (Number.isInteger(timeoutMs) && timeoutMs > 0) entry.timeout_ms = Math.min(timeoutMs, 3600000);
  if (Number.isInteger(providerHttpStatus) && providerHttpStatus >= 100 && providerHttpStatus <= 599) {
    entry.provider_http_status = providerHttpStatus;
  }
  if (typeof providerEndpoint === 'string' && /^\/(?:api\/chat|v1\/chat\/completions)$/.test(providerEndpoint)) entry.provider_endpoint = providerEndpoint;
  if (Number.isInteger(providerRequestMs) && providerRequestMs >= 0) entry.provider_request_ms = Math.min(providerRequestMs, 3600000);
  if (typeof providerContentType === 'string') entry.provider_content_type = providerContentType.split(';', 1)[0].slice(0, 96);
  if (Number.isInteger(providerContentChars) && providerContentChars >= 0) entry.provider_content_chars = Math.min(providerContentChars, 1000000000);
  if (typeof providerFinishReason === 'string' && /^[a-zA-Z0-9_.-]{1,64}$/.test(providerFinishReason)) entry.provider_finish_reason = providerFinishReason;
  if (typeof providerDone === 'boolean') entry.provider_done = providerDone;
  entry.updatedAt = now;
  appendRequestDiagnosticEvent(requestId, stage || 'diagnostic_update', {
    ...(providerEndpoint ? { provider_endpoint: providerEndpoint } : {}),
    ...(providerHttpStatus ? { http_status: providerHttpStatus } : {}),
    ...(providerRequestMs !== null ? { latency_ms: providerRequestMs } : {}),
    ...(providerContentType ? { content_type: providerContentType.split(';', 1)[0] } : {}),
    ...(errorType ? { error_type: errorType } : {}), ...(errorCode ? { error_code: errorCode } : {}),
  });
  setIntelligenceDiagnosticContext({ diagnosticId: requestId, stage: entry.stage, startedAt: entry.startedAt });
  while (requestDiagnostics.size > 64) {
    const oldest = [...requestDiagnostics.entries()].reduce((a, b) => a[1].startedAt <= b[1].startedAt ? a : b)[0];
    requestDiagnostics.delete(oldest);
  }
}

function requestDiagnosticSnapshot(requestId) {
  const entry = requestDiagnostics.get(requestId);
  if (!entry) return { state: 'not_seen', request_id: requestId };
  const now = Date.now();
  return { request_id: entry.request_id, state: entry.state, stage: entry.stage,
    error_type: entry.error_type || null, error_code: entry.error_code || null,
    error_message: entry.error_message || null,
    timeout_ms: entry.timeout_ms ?? null,
    provider_http_status: entry.provider_http_status || null,
    mcp_tool_calls: entry.mcp_tool_calls, mcp_tool_results: entry.mcp_tool_results,
    mcp_tool_failures: entry.mcp_tool_failures, sdk_messages: entry.sdk_messages,
    sdk_assistant_messages: entry.sdk_assistant_messages,
    sdk_assistant_text_blocks: entry.sdk_assistant_text_blocks,
    sdk_assistant_text_chars: entry.sdk_assistant_text_chars,
    sdk_non_assistant_text_blocks: entry.sdk_non_assistant_text_blocks,
    sdk_event_types: { ...entry.sdk_event_types }, events: entry.events.slice(-64),
    provider_endpoint: entry.provider_endpoint || null, provider_http_status: entry.provider_http_status || null,
    provider_request_ms: entry.provider_request_ms ?? null, provider_content_type: entry.provider_content_type || null,
    provider_stream_bytes: entry.provider_stream_bytes ?? null, provider_stream_chunks: entry.provider_stream_chunks ?? null,
    provider_first_byte_ms: entry.provider_first_byte_ms ?? null, provider_reasoning_chars: entry.provider_reasoning_chars ?? null,
    provider_content_chars: entry.provider_content_chars ?? null, provider_finish_reason: entry.provider_finish_reason || null,
    provider_done: entry.provider_done ?? null,
    total_elapsed_ms: Math.max(0, now - entry.startedAt),
    stage_elapsed_ms: Math.max(0, now - entry.stageStartedAt), steps: entry.steps.slice(-12) };
}

function installProviderFetchDiagnostics() {
  const originalFetch = globalThis.fetch;
  if (typeof originalFetch !== 'function' || originalFetch.__solarminerDiagnosticWrapper) return;
  const wrappedFetch = async function(input, init) {
    const requestId = activeDiagnosticId;
    const entry = typeof requestId === 'string' ? requestDiagnostics.get(requestId) : null;
    if (!entry || entry.provider !== 'ollama') return Reflect.apply(originalFetch, this, [input, init]);
    let url;
    try { url = new URL(input instanceof Request ? input.url : String(input)); }
    catch { return Reflect.apply(originalFetch, this, [input, init]); }
    const method = String(init?.method || (input instanceof Request ? input.method : 'GET')).toUpperCase();
    const endpoint = url.pathname.replace(/\/+$/, '');
    if (method !== 'POST' || !['/api/chat', '/v1/chat/completions'].includes(endpoint)) {
      return Reflect.apply(originalFetch, this, [input, init]);
    }
    const started = Date.now();
    const messagesPreview = TRACE_CONTENT_PREVIEWS ? await providerRequestPreview(input, init) : '';
    updateRequestDiagnostic(requestId, { stage: 'sdk_provider_request', providerEndpoint: endpoint });
    appendRequestDiagnosticEvent(requestId, 'provider_request_payload', { provider_endpoint: endpoint,
      ...(messagesPreview && TRACE_CONTENT_PREVIEWS ? { content_preview: messagesPreview } : {}) });
    try {
      const response = await Reflect.apply(originalFetch, this, [input, init]);
      const elapsed = Date.now() - started;
      const failed = response.status >= 400;
      updateRequestDiagnostic(requestId, { stage: failed ? 'sdk_provider_http_error' : 'sdk_provider_response_headers',
        providerEndpoint: endpoint, providerHttpStatus: response.status, providerRequestMs: elapsed,
        providerContentType: response.headers.get('content-type') || '' });
      appendRequestDiagnosticEvent(requestId, failed ? 'provider_http_error' : 'provider_response_headers', {
        provider_endpoint: endpoint, http_status: response.status, latency_ms: elapsed,
        content_type: response.headers.get('content-type') || '',
      });
      if (failed) {
        void response.clone().text().then(body => {
          appendRequestDiagnosticEvent(requestId, 'provider_http_error_body', {
            ...(TRACE_CONTENT_PREVIEWS && body ? { content_preview: body.slice(0, 240) } : {}),
          });
        }).catch(error => {
          appendRequestDiagnosticEvent(requestId, 'provider_http_error_body_unreadable', { error_type: sanitizeSdkError(error).name });
        });
      }
      if (response.ok && response.body) {
        const streamStarted = Date.now();
        let streamBytes = 0;
        let streamChunks = 0;
        let reasoningChars = 0;
        let contentChars = 0;
        let providerFinishReason = null;
        let providerDone = false;
        let firstByteMs = null;
        let lineBuffer = '';
        let streamTextLogged = false;
        const decoder = new TextDecoder();
        const observeLine = line => {
          const cleanLine = line.trim();
          if (!cleanLine) return;
          reasoningChars += providerStreamReasoningChars(cleanLine, endpoint);
          const text = providerStreamText(cleanLine, endpoint);
          contentChars += text.length;
          const completion = providerStreamCompletion(cleanLine, endpoint);
          if (completion.finishReason !== undefined && completion.finishReason !== null) providerFinishReason = String(completion.finishReason).slice(0, 64);
          if (completion.done === true) providerDone = true;
          const current = requestDiagnostics.get(requestId);
          if (current) { current.provider_reasoning_chars = reasoningChars; current.provider_content_chars = contentChars; }
          if (text && !streamTextLogged) {
            appendRequestDiagnosticEvent(requestId, 'provider_stream_text_preview', {
              ...(TRACE_CONTENT_PREVIEWS ? { content_preview: text.slice(0, 240) } : {}),
            });
            streamTextLogged = true;
          }
        };
        const reader = response.body.getReader();
        const observedBody = new ReadableStream({
          async pull(controller) {
            try {
              const { done, value } = await reader.read();
              if (done) {
                lineBuffer += decoder.decode();
                observeLine(lineBuffer);
                updateRequestDiagnostic(requestId, { stage: 'sdk_provider_stream_end' });
                appendRequestDiagnosticEvent(requestId, 'provider_stream_end', { stream_bytes: streamBytes,
                  stream_chunks: streamChunks, reasoning_chars: reasoningChars, text_chars: contentChars,
                  ...(providerFinishReason ? { stop_reason: providerFinishReason } : {}), provider_done: providerDone,
                  ...(firstByteMs !== null ? { first_byte_ms: firstByteMs } : {}) });
                const current = requestDiagnostics.get(requestId);
                if (current) { current.provider_stream_bytes = streamBytes; current.provider_stream_chunks = streamChunks;
                  current.provider_first_byte_ms = firstByteMs; current.provider_reasoning_chars = reasoningChars;
                  current.provider_content_chars = contentChars; current.provider_finish_reason = providerFinishReason;
                  current.provider_done = providerDone; }
                controller.close();
                return;
              }
              if (firstByteMs === null) firstByteMs = Date.now() - streamStarted;
              streamBytes += value?.byteLength || 0;
              streamChunks += 1;
              const current = requestDiagnostics.get(requestId);
              if (current) {
                current.provider_stream_bytes = streamBytes;
                current.provider_stream_chunks = streamChunks;
                current.provider_first_byte_ms = firstByteMs;
                current.provider_reasoning_chars = reasoningChars;
              }
              lineBuffer += decoder.decode(value, { stream: true });
              const lines = lineBuffer.split(/\r?\n/);
              lineBuffer = lines.pop() || '';
              for (const line of lines) observeLine(line);
              if (lineBuffer.length > 1_000_000) lineBuffer = lineBuffer.slice(-256_000);
              controller.enqueue(value);
            } catch (error) {
              const safe = sanitizeSdkError(error);
              updateRequestDiagnostic(requestId, { stage: 'sdk_provider_stream_error', errorType: safe.name,
                errorCode: typeof error?.code === 'string' ? error.code : null });
              appendRequestDiagnosticEvent(requestId, 'provider_stream_error', { stream_bytes: streamBytes,
                stream_chunks: streamChunks, ...(firstByteMs !== null ? { first_byte_ms: firstByteMs } : {}), error_type: safe.name });
              writeIntelligenceDiagnostic({ diagnosticId: requestId, stage: 'sdk_provider_stream_error',
                durationMs: Date.now() - streamStarted, source: 'ollama_provider_stream', error });
              controller.error(error);
            }
          },
          async cancel(reason) {
            appendRequestDiagnosticEvent(requestId, 'provider_stream_cancelled', { stream_bytes: streamBytes,
              stream_chunks: streamChunks, ...(firstByteMs !== null ? { first_byte_ms: firstByteMs } : {}) });
            await reader.cancel(reason);
          },
        });
        const observedResponse = new Response(observedBody, { status: response.status, statusText: response.statusText,
          headers: response.headers });
        try { Object.defineProperty(observedResponse, 'url', { value: response.url, configurable: true }); } catch {}
        return observedResponse;
      }
      return response;
    } catch (error) {
      const safe = sanitizeSdkError(error);
      updateRequestDiagnostic(requestId, { stage: 'sdk_provider_transport_error', errorType: safe.name,
        errorCode: typeof error?.code === 'string' ? error.code : null,
        providerEndpoint: endpoint, providerRequestMs: Date.now() - started });
      writeIntelligenceDiagnostic({ diagnosticId: requestId, stage: 'sdk_provider_transport_error',
        durationMs: Date.now() - started, source: 'ollama_provider_fetch', error });
      throw error;
    }
  };
  Object.defineProperty(wrappedFetch, '__solarminerDiagnosticWrapper', { value: true });
  globalThis.fetch = wrappedFetch;
}

installProviderFetchDiagnostics();

async function persistentSessionId(development = false) {
  await mkdir(cwd, { recursive: true, mode: 0o700 });
  const sessionPath = join(cwd, development ? 'development-session.id' : 'resident-session.id');
  try {
    const value = (await readFile(sessionPath, 'utf8')).trim();
    if (/^[0-9a-f-]{36}$/i.test(value)) return value;
    throw new Error('resident_session_id_invalid');
  } catch (error) {
    if (error?.code !== 'ENOENT') throw error;
  }
  const value = randomUUID();
  try {
    const file = await open(sessionPath, 'wx', 0o600);
    try { await file.writeFile(`${value}\n`, 'utf8'); await file.sync(); }
    finally { await file.close(); }
    return value;
  } catch (error) {
    if (error?.code !== 'EEXIST') throw error;
    const raced = (await readFile(sessionPath, 'utf8')).trim();
    if (!/^[0-9a-f-]{36}$/i.test(raced)) throw new Error('resident_session_id_invalid');
    return raced;
  }
}

function workspaceRelativePath(rawPath) {
  if (typeof rawPath !== 'string' || !rawPath || rawPath.includes('\0')) return null;
  const target = resolve(developmentWorkspace, rawPath);
  const relativePath = relative(developmentWorkspace, target);
  if (!relativePath || relativePath === '.' || relativePath.startsWith(`..${sep}`) || relativePath === '..' || isAbsolute(relativePath)) return null;
  return { target, relativePath, auditPath: relativePath.split(sep).join('/') };
}

// BEGIN repository-relative-path
let repositoryRootPromise = null;
async function repositoryRelativePath(rawPath) {
  if (typeof rawPath !== 'string' || !rawPath || rawPath.includes('\0') || isAbsolute(rawPath)) return null;
  if (!repositoryRootPromise) {
    repositoryRootPromise = gitWorkspace(['rev-parse', '--show-toplevel']).then(({ stdout }) => {
      const root = resolve(stdout.trim());
      const workspacePath = relative(root, developmentWorkspace);
      if (workspacePath === '..' || workspacePath.startsWith(`..${sep}`) || isAbsolute(workspacePath)) {
        throw new Error('development_workspace_outside_repository');
      }
      return root;
    }).catch(error => { repositoryRootPromise = null; throw error; });
  }
  const root = await repositoryRootPromise;
  const target = resolve(root, rawPath);
  const relativePath = relative(root, target);
  if (!relativePath || relativePath === '.' || relativePath === '..' || relativePath.startsWith(`..${sep}`) || isAbsolute(relativePath)) return null;
  const components = relativePath.split(sep);
  let cursor = root;
  try {
    const rootInfo = await lstat(root);
    if (!rootInfo.isDirectory() || rootInfo.isSymbolicLink()) return null;
    for (const component of components) {
      cursor = join(cursor, component);
      try {
        const info = await lstat(cursor);
        if (info.isSymbolicLink()) return null;
      } catch (error) {
        if (error?.code !== 'ENOENT') return null;
        break;
      }
    }
  } catch { return null; }
  return { target, relativePath, auditPath: relativePath.split(sep).join('/') };
}
// END repository-relative-path

async function isWorkspaceToolAllowed(name, input) {
  if (!developmentFileTools.has(name) || !input || typeof input !== 'object') return false;
  const rawPath = ['Read', 'Edit', 'Write'].includes(name) ? input.file_path : input.path;
  if (name === 'Glob' || name === 'Grep') {
    const pattern = name === 'Glob' ? input.pattern : input.glob;
    if (typeof pattern === 'string' && pattern.split(/[\\/]/).includes('..')) return false;
    if (rawPath === undefined) return true;
  }
  if (typeof rawPath !== 'string') return false;
  const resolved = workspaceRelativePath(rawPath);
  if (!resolved) return false;
  const { target, relativePath } = resolved;
  const components = relativePath.split(sep);
  if (components.includes('.git') || components.some(part => part === '.github')) return false;
  if (['Edit', 'Write'].includes(name)) {
    const normalized = relativePath.split(sep).join('/');
    const protectedPaths = [
      /^packaging\//,
      /^src\/solarminer_gateway\/(?:app|identity|energy_engine|energy_registry|smart_device_engine|connectors|connector_[^/]+|deye_modbus|shelly_[^/]+|tuya_[^/]+|signed_activation|deployment_recovery|database_backup|recovery|system_update_pipeline|updates|update_[^/]+|scheduled_update_check|worker_ipc|intelligence_bootstrap_[^/]+|system_components)\.py$/,
      /^tools\/solarminer_intelligence_mcp\/(?:agent-service|server|sdk-diagnostics|scheduled-analysis-policy)\.(?:mjs|js)$/,
      /^web\/pwa\/(?:service-worker\.js|manifest\.webmanifest|[^/]*auth[^/]*)$/i,
    ];
    if (protectedPaths.some(pattern => pattern.test(normalized))) return false;
  }
  let cursor = developmentWorkspace;
  try {
    const rootInfo = await lstat(developmentWorkspace);
    if (!rootInfo.isDirectory() || rootInfo.isSymbolicLink()) return false;
    for (const component of components) {
      cursor = join(cursor, component);
      try {
        const info = await lstat(cursor);
        if (info.isSymbolicLink()) return false;
      } catch (error) {
        if (error?.code !== 'ENOENT') return false;
        break;
      }
    }
  } catch { return false; }
  const isTestPath = components.some(component => ['test', 'tests', '__tests__'].includes(component)) ||
    /(?:^|\/)[^/]+\.(?:test|spec)\.(?:mjs|cjs|js|ts|py)$/.test(relativePath.split(sep).join('/'));
  if (isTestPath && ['Edit', 'Write'].includes(name)) {
    try { await stat(target); return false; }
    catch (error) { if (error?.code !== 'ENOENT') return false; }
  }
  return true;
}

async function auditDeniedTool(name) {
  const tool = typeof name === 'string' && /^[A-Za-z0-9_.:-]{1,120}$/.test(name) ? name : 'unknown_tool';
  try {
    const response = await fetch(`${base}/agent-events`, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${process.env.SOLARMINER_INTELLIGENCE_TOKEN}`,
        'Content-Type': 'application/json',
        Accept: 'application/json',
      },
      body: JSON.stringify({ event: 'tool_denied', tool }),
      signal: AbortSignal.timeout(5000),
    });
    return response.ok;
  } catch {
    return false;
  }
}

async function auditWorkspaceAction(event, tool, relativePath) {
  try {
    const response = await fetch(`${base}/agent-events`, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${process.env.SOLARMINER_INTELLIGENCE_TOKEN}`,
        'Content-Type': 'application/json', Accept: 'application/json',
      },
      body: JSON.stringify({ event, tool, path: relativePath }),
      signal: AbortSignal.timeout(5000),
    });
    return response.ok;
  } catch { return false; }
}

function send(response, status, body) {
  response.writeHead(status, { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' });
  response.end(JSON.stringify(body));
}

async function readBody(request, maxBytes = 12000) {
  const chunks = [];
  let bytes = 0;
  for await (const chunk of request) {
    bytes += chunk.length;
    if (bytes > maxBytes) throw new Error('request_too_large');
    chunks.push(chunk);
  }
  return JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}');
}

function inferenceConfig(provider) {
  if (provider === 'ollama') {
    const model = process.env.SOLARMINER_OLLAMA_MODEL || 'qwen3.5:9b-q4_K_M';
    return {
      model,
      env: {
        CLAUDE_CODE_USE_OPENAI: '1',
        OPENAI_BASE_URL: process.env.SOLARMINER_OLLAMA_BASE_URL || 'http://127.0.0.1:11434/v1',
        // Ollama's OpenAI-compatible endpoint ignores the key; keep a fixed
        // local sentinel rather than forwarding any cloud credential.
        OPENAI_API_KEY: 'ollama-local',
        OPENAI_MODEL: model,
      },
    };
  }
  if (provider === 'openai') {
    if (!process.env.OPENAI_API_KEY) throw new Error('openai_credential_not_configured');
    if (!process.env.OPENAI_MODEL) throw new Error('openai_model_not_configured');
    return {
      model: process.env.OPENAI_MODEL,
      env: {
        CLAUDE_CODE_USE_OPENAI: '1',
        OPENAI_BASE_URL: 'https://api.openai.com/v1',
        OPENAI_API_KEY: process.env.OPENAI_API_KEY,
        OPENAI_MODEL: process.env.OPENAI_MODEL,
      },
    };
  }
  throw new Error('provider_invalid');
}

async function localModelStatus() {
  const model = process.env.SOLARMINER_OLLAMA_MODEL || 'qwen3.5:9b-q4_K_M';
  const baseUrl = (process.env.SOLARMINER_OLLAMA_BASE_URL || 'http://127.0.0.1:11434/v1').replace(/\/v1\/?$/, '');
  try {
    const tagsResponse = await fetch(`${baseUrl}/api/tags`, { signal: AbortSignal.timeout(2000) });
    if (!tagsResponse.ok) throw new Error('ollama_runtime_unavailable');
    const tags = await tagsResponse.json();
    const matches = item => item?.name === model || item?.model === model;
    const installed = Array.isArray(tags.models) && tags.models.some(matches);
    let loaded = false;
    try {
      const psResponse = await fetch(`${baseUrl}/api/ps`, { signal: AbortSignal.timeout(2000) });
      if (psResponse.ok) {
        const ps = await psResponse.json();
        loaded = Array.isArray(ps.models) && ps.models.some(matches);
      }
    } catch { /* A loaded-model query must not invalidate the installed-model list. */ }
    return {
      runtime: 'available', model,
      installed,
      loaded,
      working: active,
    };
  } catch {
    return { runtime: 'unavailable', model, installed: false, loaded: false, working: active };
  }
}

async function runAnalysis(prompt, { development = false, provider = 'ollama', diagnosticId = null,
  timeoutOverrideMs = null, scheduledTopicId = null, repairMode = false } = {}) {
  if (scheduledTopicId !== null && !['readings', 'solar_forecast', 'gateway_communication',
    'automations', 'software_quality', 'surplus_management'].includes(scheduledTopicId)) {
    throw new Error('scheduled_analysis_topic_invalid');
  }
  const analysisStartedAt = Date.now();
  setIntelligenceDiagnosticContext({ diagnosticId, stage: 'provider_precheck', startedAt: analysisStartedAt });
  updateRequestDiagnostic(diagnosticId, { stage: 'provider_precheck' });
  const diagnosticEntry = typeof diagnosticId === 'string' ? requestDiagnostics.get(diagnosticId) : null;
  if (diagnosticEntry) diagnosticEntry.provider = provider;
  const inference = inferenceConfig(provider);
  if (provider === 'ollama') {
    const local = await localModelStatus();
    if (local.runtime !== 'available') throw new Error('ollama_runtime_unavailable');
    if (!local.installed) throw new Error('ollama_model_not_installed');
  }
  if (!process.env.SOLARMINER_INTELLIGENCE_TOKEN) throw new Error('solarminer_service_credential_not_configured');
  if (development) {
    const workspace = await stat(developmentWorkspace).catch(() => null);
    if (!workspace?.isDirectory()) throw new Error('development_workspace_unavailable');
  }
  if (active) throw new Error('analysis_busy');
  if (Date.now() - windowStartedAt >= 60 * 60 * 1000) {
    requestCount = 0;
    windowStartedAt = Date.now();
  }
  if (requestCount >= 30) throw new Error('analysis_hourly_limit_reached');
  requestCount += 1;
  active = true;
  activeDiagnosticId = diagnosticId;
  const abortController = new AbortController();
  const deniedTools = new Set();
  const scheduledToolFailures = [];
  const scheduledToolCalls = [];
  let scheduledToolFailureCount = 0;
  // The 9B local model can take several minutes on CPU. The PWA, Gateway and
  // Nginx use slightly longer deadlines so the model's own timeout is decisive.
  const timeoutMs = Number.isInteger(timeoutOverrideMs) && timeoutOverrideMs > 0
    ? Math.min(timeoutOverrideMs, 2 * 60 * 60 * 1000)
    : development ? 20 * 60 * 1000 : 300000;
  let timeoutTriggered = false;
  const timeout = setTimeout(() => {
    timeoutTriggered = true;
    updateRequestDiagnostic(diagnosticId, { stage: 'sdk_timeout_abort', errorType: 'InferenceTimeout', errorCode: 'SDK_TIMEOUT', timeoutMs });
    appendRequestDiagnosticEvent(diagnosticId, 'sdk_timeout_triggered', { timeout_ms: timeoutMs });
    abortController.abort();
  }, timeoutMs);
  try {
    updateRequestDiagnostic(diagnosticId, { stage: 'sdk_query_start' });
    const agentQuery = query({
      prompt,
      options: {
        cwd: development ? developmentWorkspace : cwd,
        sessionId: repairMode || scheduledTopicId ? randomUUID() : development ? await persistentSessionId(true)
          : process.env.SOLARMINER_INTELLIGENCE_SESSION_ID || await persistentSessionId(),
        permissionMode: 'default',
        ...analysisToolRestrictions({ scheduledTopicId, repairMode }),
        model: inference.model,
        env: inference.env,
        abortController,
        systemPrompt: repairMode
          ? 'You are reformatting one supplied SolarMiner report. Do not use tools, add evidence, infer facts, or refer to prior sessions. Return only the supplied information in the required JSON structure. If a finding is incomplete, omit it; if no complete findings remain, return an empty findings array and explain that in the summary.'
          : scheduledTopicId
          ? `You are SolarMiner Intelligence evaluating only ${scheduledTopicId}. Use exactly one call to solarminer_topic_history, then at most one source-code listing and two small reads from the exact Gateway release version returned by the history. Do not call other tools, repeat calls, or ask for unrelated data. Preserve evidence timestamps, version, source and truncation markers; never infer unavailable facts. Return only compact valid JSON with a title, a concise summary and at most three findings. Each finding must include observed evidence, a concrete suggestion and evidence references. Never execute changes, commands or device controls. If the evidence is incomplete, say what could not be established and return no unsupported findings.`
          : development
          ? 'You are SolarMiner Intelligence in an isolated source-development session. Use the read-only SolarMiner MCP tools to verify the reported problem, then make a focused code change in this checkout only when evidence supports it. Add new regression tests when useful, but do not edit existing test files, release workflows, Git metadata, signing material, or claim tests were run. After a source change, invoke solarminer_validate_intelligence_workspace with gateway-python for Gateway Python changes, intelligence for MCP/agent changes, or both when appropriate, and report the exact results. You have no shell or publication tools. Do not access or modify the live installation, database, settings, services, or devices. Report evidence, exact changed files, and validation still required. Essential energy and protection behavior must remain local and independent of the cloud model.'
          : 'You are SolarMiner Intelligence. Use only the read-only SolarMiner MCP tools. Never claim live device data when a tool marks it cached or unavailable. Compare all Gateway-reported equipment, energy-engine readings, production/consumption forecasts and history. Evaluate forecast error, bias, confidence and calibration using the Energy Engine evidence. Analyze update failures/rollbacks from persisted diagnostics. Compare device commands with later observed state, clearly distinguishing confirmed, unconfirmed and unavailable responses. Assess DPS mappings using exact product identity and source confidence; label unknowns and conflicts, never guess a physical meaning or unit. MAC/IP discovery is limited to cached inventory; do not scan the LAN. You may formulate concrete, testable software-change proposals for any engine, with evidence and regression tests, but never execute a device command, change active settings, edit production code, bypass tests/signatures/recovery, or claim a proposed algorithm is validated. Essential energy and protection behavior must remain local and independent of the cloud model.',
        // The MCP subprocess must not inherit the OpenAI credential. OpenClaude
        // merges its parent environment into stdio-server environments, so run
        // the trusted env utility in clean-environment mode and pass only the
        // Gateway endpoint, service token, CA bundle and Node runtime onward.
        mcpServers: {
          solarminer: {
            type: 'stdio',
            command: '/usr/bin/env',
            args: ['-i',
              `PATH=${process.env.PATH || '/usr/bin:/bin'}`,
              `SOLARMINER_INTELLIGENCE_URL=${base}`,
              `SOLARMINER_INTELLIGENCE_DEV_WORKSPACE=${developmentWorkspace}`,
              'SOLARMINER_INTELLIGENCE_TOKEN_FILE=/usr/share/solarminer/intelligence-mcp/service.token',
              `NODE_EXTRA_CA_CERTS=${process.env.SOLARMINER_GATEWAY_CA || '/usr/share/solarminer/intelligence-agent/gateway-ca.crt'}`,
              ...(scheduledTopicId ? [`SOLARMINER_INTELLIGENCE_ANALYSIS_TOPIC=${scheduledTopicId}`] : []),
              process.env.SOLARMINER_NODE || process.execPath,
              process.env.SOLARMINER_MCP_SERVER || '/usr/share/solarminer/intelligence-mcp/server.mjs'],
            env: {},
          },
        },
        canUseTool: async (name, input) => {
          if (repairMode) {
            deniedTools.add(name);
            await auditDeniedTool(name);
            return { behavior: 'deny', message: 'Tools are disabled while reformatting a report.' };
          }
          if (allowedTools.has(name)) return { behavior: 'allow' };
          if (development && name === developmentValidationTool) return { behavior: 'allow' };
          if (development && await isWorkspaceToolAllowed(name, input)) {
            if (['Edit', 'Write'].includes(name)) {
              const target = workspaceRelativePath(input.file_path);
              const event = name === 'Edit' ? 'workspace_file_edit' : 'workspace_file_write';
              if (!target || !await auditWorkspaceAction(event, name, target.auditPath)) {
                await auditDeniedTool(name);
                return { behavior: 'deny', message: 'Workspace write denied because its audit record could not be stored.' };
              }
            }
            return { behavior: 'allow' };
          }
          // Record the denied action centrally before returning the denial. If
          // the audit endpoint is unavailable, the tool remains denied anyway.
          deniedTools.add(name);
          await auditDeniedTool(name);
          if (scheduledTopicId) appendRequestDiagnosticEvent(diagnosticId, 'scheduled_tool_denied', { tool_name: name });
          return { behavior: 'deny', message: development
            ? 'Only read-only SolarMiner MCP tools and file operations confined to the isolated source workspace are allowed.'
            : 'Only the read-only SolarMiner MCP tools are allowed.' };
        },
      },
    });
    const text = [];
    const finalAnswerTracker = createFinalAnswerTracker();
    updateRequestDiagnostic(diagnosticId, { stage: 'sdk_stream_wait' });
    for await (const message of agentQuery) {
      const messageType = typeof message?.type === 'string' ? message.type : 'unknown';
      const messageSubtype = typeof message?.subtype === 'string' ? message.subtype : null;
      if (message?.type === 'result' && Array.isArray(message.errors) && message.errors.length) {
        const errors = message.errors.slice(0, 20);
        const summaries = errors.map(error => sanitizeSdkError(error).message).filter(Boolean);
        for (const error of errors) writeIntelligenceDiagnostic({ diagnosticId, stage: `sdk_result_${message.subtype || 'error'}`,
          durationMs: Date.now() - analysisStartedAt, source: 'openclaude_sdk_result_error', error });
        if (summaries.length) updateRequestDiagnostic(diagnosticId, { errorType: message.subtype || 'OpenClaudeResultError',
          errorMessage: summaries.join(' | ') });
      }
      const blocks = Array.isArray(message?.message?.content) ? message.message.content : [];
      const toolNamesByUseId = requestDiagnostics.get(diagnosticId)?.toolNamesByUseId || new Map();
      for (const block of blocks) {
        if (block?.type === 'tool_use' && typeof block.id === 'string' && typeof block.name === 'string') {
          toolNamesByUseId.set(block.id, block.name.slice(0, 96));
          if (scheduledTopicId) {
            scheduledToolCalls.push(block.name.slice(0, 96));
            if (scheduledToolCalls.length > 24) scheduledToolCalls.shift();
          }
        }
      }
      const diagnosticEntry = requestDiagnostics.get(diagnosticId);
      if (diagnosticEntry) diagnosticEntry.toolNamesByUseId = toolNamesByUseId;
      const toolUses = blocks.filter(item => item?.type === 'tool_use').length;
      const toolResultBlocks = blocks.filter(item => item?.type === 'tool_result');
      const toolResults = toolResultBlocks.length;
      const toolFailures = toolResultBlocks.filter(item => item.is_error === true).length;
      for (const failedResult of toolResultBlocks.filter(item => item.is_error === true)) {
        scheduledToolFailureCount += 1;
        const toolName = typeof failedResult.tool_use_id === 'string' ? toolNamesByUseId.get(failedResult.tool_use_id) : null;
        const detail = Array.isArray(failedResult.content)
          ? failedResult.content.filter(part => typeof part?.text === 'string').map(part => part.text).join(' ').slice(0, 1200)
          : typeof failedResult.content === 'string' ? failedResult.content.slice(0, 1200) : '';
        const safeDetail = sanitizeSdkError(detail || 'A ferramenta devolveu um erro sem detalhe.').message.replace(/[\r\n\t]+/g, ' ').slice(0, 280);
        scheduledToolFailures.push({ tool: toolName || 'ferramenta sem nome', detail: safeDetail });
        if (scheduledToolFailures.length > 12) scheduledToolFailures.shift();
        appendRequestDiagnosticEvent(diagnosticId, 'mcp_tool_failed', {
          ...(toolName ? { tool_name: toolName } : {}), tool_error: true,
        });
      }
      const textBlocks = blocks.filter(item => item?.type === 'text' && typeof item.text === 'string');
      const contentPreview = textBlocks.map(item => item.text).join(' ').slice(0, 240);
      const entry = typeof diagnosticId === 'string' ? requestDiagnostics.get(diagnosticId) : null;
      if (entry) {
        entry.sdk_messages += 1;
        entry.sdk_event_types[messageType] = (entry.sdk_event_types[messageType] || 0) + 1;
        if (messageType === 'assistant') {
          entry.sdk_assistant_messages += 1;
          entry.sdk_assistant_text_blocks += textBlocks.length;
          entry.sdk_assistant_text_chars += textBlocks.reduce((sum, item) => sum + item.text.length, 0);
        } else {
          entry.sdk_non_assistant_text_blocks += textBlocks.length;
        }
      }
      appendRequestDiagnosticEvent(diagnosticId, 'sdk_event_received', {
        sdk_type: messageType, ...(messageSubtype ? { sdk_subtype: messageSubtype } : {}),
        content_block_types: [...new Set(blocks.map(item => typeof item?.type === 'string' ? item.type : 'unknown'))],
        text_blocks: textBlocks.length,
        text_chars: textBlocks.reduce((sum, item) => sum + item.text.length, 0),
        tool_uses: toolUses, tool_results: toolResults,
        ...(typeof message?.stop_reason === 'string' ? { stop_reason: message.stop_reason } : {}),
        ...(Number.isFinite(message?.duration_ms) ? { duration_ms: message.duration_ms } : {}),
        ...(Number.isFinite(message?.duration_api_ms) ? { duration_api_ms: message.duration_api_ms } : {}),
        ...(contentPreview && TRACE_CONTENT_PREVIEWS ? { content_preview: contentPreview } : {}),
      });
      if (entry && toolUses) entry.mcp_tool_calls += toolUses;
      if (entry && toolResults) entry.mcp_tool_results += toolResults;
      if (entry && toolFailures) entry.mcp_tool_failures += toolFailures;
      if (toolResults) updateRequestDiagnostic(diagnosticId, { stage: 'mcp_tool_result' });
      else if (toolUses) updateRequestDiagnostic(diagnosticId, { stage: 'mcp_tool_call' });
      else if (messageType === 'assistant' && textBlocks.some(item => item.text.trim())) {
        updateRequestDiagnostic(diagnosticId, { stage: 'sdk_assistant_text_received' });
      }
      if (messageType === 'assistant') {
        for (const item of textBlocks) text.push(item.text);
      }
      finalAnswerTracker.observe(message, textBlocks, toolUses);
    }
    const answer = text.join('\n').trim().slice(0, 16000);
    const finalAnswer = finalAnswerTracker.get();
    if (!answer && !finalAnswer.text) {
      const entry = typeof diagnosticId === 'string' ? requestDiagnostics.get(diagnosticId) : null;
      const stage = entry?.sdk_assistant_text_blocks
        ? 'sdk_assistant_text_empty' : 'sdk_stream_complete_no_assistant_text';
      updateRequestDiagnostic(diagnosticId, { stage, state: 'failed', errorType: 'EmptyAssistantResponse' });
      throw new Error('analysis_returned_no_text');
    }
    updateRequestDiagnostic(diagnosticId, { stage: 'sdk_completed', state: 'completed' });
    return { status: 'ok', answer, provider, finalAnswer: finalAnswer.text,
      finalAnswerSource: finalAnswer.source, deniedTools: [...deniedTools].slice(0, 20),
      toolFailures: scheduledToolFailures, toolFailureCount: scheduledToolFailureCount,
      toolCalls: scheduledToolCalls };
  } catch (error) {
    const current = typeof diagnosticId === 'string' ? requestDiagnostics.get(diagnosticId) : null;
    const safeError = sanitizeSdkError(error);
    const toolFailureCode = scheduledTopicId && deniedTools.size
      ? repeatedToolFailureReason('', [...deniedTools]) : '';
    writeIntelligenceDiagnostic({ diagnosticId, stage: current?.stage || 'sdk_query_exception',
      durationMs: Date.now() - analysisStartedAt, source: 'openclaude_query_exception', error });
    updateRequestDiagnostic(diagnosticId, { state: 'failed', errorType: safeError.name || 'Error',
      errorCode: timeoutTriggered ? 'SDK_TIMEOUT' : toolFailureCode || (typeof error?.code === 'string' ? error.code : null),
      errorMessage: safeError.message });
    if (scheduledTopicId && scheduledToolFailures.length) {
      try { error.toolFailures = [...scheduledToolFailures]; error.toolFailureCount = scheduledToolFailureCount;
        error.toolCalls = [...scheduledToolCalls]; } catch { /* SDK error can be immutable */ }
    }
    if (toolFailureCode) {
      appendRequestDiagnosticEvent(diagnosticId, 'scheduled_tool_failure_stop', { denied_tools: [...deniedTools].slice(0, 20) });
      throw Object.assign(new Error(toolFailureCode), { errorCode: toolFailureCode, cause: error,
        toolFailures: [...scheduledToolFailures], toolFailureCount: scheduledToolFailureCount,
        deniedTools: [...deniedTools], toolCalls: [...scheduledToolCalls] });
    }
    throw error;
  } finally {
    clearTimeout(timeout);
    if (activeDiagnosticId === diagnosticId) activeDiagnosticId = null;
    active = false;
  }
}

const analysisTopics = [
  { id: 'readings', title: 'Qualidade e continuidade das leituras', hour: 0 },
  { id: 'solar_forecast', title: 'Precisão da previsão solar', hour: 4 },
  { id: 'gateway_communication', title: 'Comunicação e desempenho do Gateway', hour: 8 },
  { id: 'automations', title: 'Fiabilidade dos automatismos', hour: 12 },
  { id: 'software_quality', title: 'Qualidade do software e regressões', hour: 16 },
  { id: 'surplus_management', title: 'Gestão de excedentes e autoconsumo', hour: 20 },
];
const sourceRepository = 'solargualdimpais-bot/TheSolarMiner';
const processedAnalysisSlots = new Set();
const scheduledAnalysisStatus = {
  state: 'starting', last_check_at: null, last_successful_check_at: null,
  last_run_at: null, last_error_code: null, current_topic_id: null,
  current_scheduled_for_utc: null, analysis_started_at: null,
};

async function readSourceBaseCommit() {
  const response = await fetch(`https://api.github.com/repos/${sourceRepository}/commits/main`, {
    headers: { Accept: 'application/vnd.github+json', 'User-Agent': 'SolarMiner-Intelligence' },
    signal: AbortSignal.timeout(10000),
  });
  if (!response.ok) throw new Error(`source_commit_read_failed_${response.status}`);
  const payload = await response.json();
  if (typeof payload?.sha !== 'string' || !/^[0-9a-f]{40}$/i.test(payload.sha)) {
    throw new Error('source_commit_response_invalid');
  }
  return payload.sha.toLowerCase();
}

async function loadAnalysisSchedule() {
  const response = await fetch(`${base}/analysis-schedule`, {
    headers: { Authorization: `Bearer ${process.env.SOLARMINER_INTELLIGENCE_TOKEN}`, Accept: 'application/json' },
    signal: AbortSignal.timeout(15000),
  });
  if (!response.ok) throw new Error(`analysis_schedule_read_failed_${response.status}`);
  return response.json();
}

// BEGIN scheduled-report-parsing
function createFinalAnswerTracker() {
  let finalText = '';
  let resultText = '';
  return {
    observe(message, textBlocks, toolUses) {
      if (message?.type === 'assistant') {
        const text = textBlocks.map(item => item.text).join('\n').trim();
        if (toolUses > 0) finalText = '';
        else if (text) finalText = text;
      } else if (message?.type === 'result' && message.subtype === 'success' &&
          typeof message.result === 'string' && message.result.trim()) {
        resultText = message.result.trim();
      }
    },
    get() {
      const text = finalText || resultText;
      return { text: text.slice(0, 16000), source: finalText ? 'assistant_text_message' : resultText ? 'sdk_result' : 'none' };
    },
  };
}

function stripModelWrappers(text) {
  return String(text).replace(/<think>[\s\S]*?<\/think>/gi, ' ').trim();
}

function jsonObjectCandidates(text) {
  const found = [];
  let stack = [];
  let rootStart = -1;
  let rootType = '';
  let inString = false;
  let escaped = false;
  let incomplete = false;
  for (let index = 0; index < text.length; index += 1) {
    const char = text[index];
    if (inString) {
      if (escaped) escaped = false;
      else if (char === '\\') escaped = true;
      else if (char === '"') inString = false;
      continue;
    }
    if (stack.length && char === '"') { inString = true; continue; }
    if (char === '{' || char === '[') {
      if (!stack.length) { rootStart = index; rootType = char; }
      stack.push(char);
      continue;
    }
    if (char !== '}' && char !== ']') continue;
    const expected = char === '}' ? '{' : '[';
    if (!stack.length || stack.at(-1) !== expected) {
      if (rootStart >= 0) incomplete = true;
      stack = [];
      rootStart = -1;
      rootType = '';
      continue;
    }
    stack.pop();
    if (!stack.length) {
      if (rootType === '{') {
        try {
          const value = JSON.parse(text.slice(rootStart, index + 1));
          if (value && typeof value === 'object' && !Array.isArray(value)) found.push(value);
        } catch { /* Balanced prose braces are not JSON candidates. */ }
      }
      rootStart = -1;
      rootType = '';
    }
  }
  if (stack.length) incomplete = true;
  return { found, incomplete };
}

function extractReportObject(text) {
  if (typeof text !== 'string' || !text.trim()) return null;
  const scan = jsonObjectCandidates(stripModelWrappers(text));
  if (scan.incomplete || scan.found.length !== 1) return null;
  const report = scan.found[0];
  return Array.isArray(report.findings) ? report : null;
}

function parseScheduledReport(answer, topic, { rawText = answer } = {}) {
  const report = extractReportObject(answer);
  const invalid = () => ({ title: topic.title,
    summary: 'O agente não devolveu um relatório completo no formato estruturado esperado.',
    findings: [], reportText: rawText, errorCode: 'analysis_response_invalid' });
  if (!report || typeof report.title !== 'string' || !report.title.trim() ||
      typeof report.summary !== 'string' || !report.summary.trim() || report.findings.length > 3) return invalid();
  const findings = [];
  for (const item of report.findings) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) return invalid();
    const title = typeof item.title === 'string' ? item.title.trim().slice(0, 180) : '';
    const observed = typeof item.observed === 'string' ? item.observed.trim().slice(0, 4000) : '';
    const suggestion = typeof item.suggestion === 'string' ? item.suggestion.trim().slice(0, 4000) : '';
    const evidence = Array.isArray(item.evidence)
      ? item.evidence.filter(value => typeof value === 'string' && value.trim()).slice(0, 12) : [];
    if (!title || !observed || !suggestion || !evidence.length) return invalid();
    findings.push({ title, observed, suggestion, evidence,
      files: Array.isArray(item.files) ? item.files.filter(value => typeof value === 'string').slice(0, 24) : [],
      test_plan: typeof item.test_plan === 'string' ? item.test_plan.slice(0, 2000) : '' });
  }
  return { title: report.title.trim().slice(0, 180), summary: report.summary.trim().slice(0, 4000),
    findings, reportText: rawText, report: { title: report.title, summary: report.summary, findings } };
}

function repeatedToolFailureReason(answer, deniedTools = []) {
  if (Array.isArray(deniedTools) && deniedTools.length) return 'analysis_tool_failures';
  if (typeof answer !== 'string') return '';
  return /Stopped:\s*repeated tool failures detected|Tool calls failed\s+\d+\s+times(?:\s+with\s+[`'"].*?[`'"])?/i.test(answer)
    ? 'analysis_tool_failures' : '';
}

function scheduledReportRepairPrompt(topic, previousAnswer) {
  const maxChars = 6000;
  if (typeof previousAnswer !== 'string' || !previousAnswer.trim() || previousAnswer.length > maxChars) return null;
  return `A resposta anterior à avaliação do tema “${topic.title}” não está no formato exigido. Reorganiza apenas a informação recebida em JSON válido. Não chames ferramentas e não acrescentes factos, evidências, ficheiros, métricas, datas ou propostas. Omite achados sem título, observação, sugestão e evidência; se nenhum estiver completo, devolve findings vazio e explica porquê no summary. Devolve exclusivamente: {"title":"...","summary":"...","findings":[{"title":"...","observed":"...","suggestion":"...","evidence":["..."],"files":["..."],"test_plan":"..."}]}.\n\nResposta anterior:\n${previousAnswer}`;
}

function boundedRepairReportText(original, correction) {
  let originalResponse = String(original || '').slice(0, 6000);
  let correctionResponse = String(correction || '').slice(0, 12000);
  let originalTruncated = originalResponse.length < String(original || '').length;
  let correctionTruncated = correctionResponse.length < String(correction || '').length;
  const serialize = () => JSON.stringify({ original_response: originalResponse,
    correction_response: correctionResponse,
    ...(originalTruncated ? { original_truncated: true } : {}),
    ...(correctionTruncated ? { correction_truncated: true } : {}) });
  let serialized = serialize();
  while (serialized.length > 19000 && correctionResponse.length) {
    correctionResponse = correctionResponse.slice(0, Math.max(0, correctionResponse.length - 500));
    correctionTruncated = true;
    serialized = serialize();
  }
  while (serialized.length > 19000 && originalResponse.length) {
    originalResponse = originalResponse.slice(0, Math.max(0, originalResponse.length - 500));
    originalTruncated = true;
    serialized = serialize();
  }
  return serialized;
}

function appendToolFailureEvidence(reportText, failures = [], deniedTools = [], toolCalls = [], failureCount = 0) {
  const lines = [];
  for (const failure of failures.slice(0, 8)) {
    const detail = sanitizeSdkError(String(failure.detail || 'falha sem detalhe')).message.replace(/[\r\n\t]+/g, ' ').slice(0, 280);
    lines.push(`- ${String(failure.tool || 'ferramenta').slice(0, 96)}: ${detail}`);
  }
  for (const tool of deniedTools.slice(0, 8)) lines.push(`- ${String(tool).slice(0, 96)}: chamada recusada pela política de ferramentas.`);
  if (!lines.length && !toolCalls.length) return String(reportText || '').slice(0, 19000);
  const sections = [];
  if (toolCalls.length) sections.push(`Sequência de ferramentas (${toolCalls.length} chamadas registadas): ${toolCalls.slice(0, 24).map((name, index) => `${index + 1}. ${String(name).slice(0, 96)}`).join(' → ')}`);
  if (lines.length) sections.push(`Falhas de ferramentas (${Math.max(failureCount, failures.length)} observadas; ${failures.length} detalhes guardados):\n${lines.join('\n')}`);
  const suffix = `\n\nDiagnóstico das ferramentas (evidência técnica, não validada como causa-raiz):\n${sections.join('\n')}`;
  return `${String(reportText || '').slice(0, Math.max(0, 19000 - suffix.length))}${suffix}`;
}

async function prepareScheduledReport(topic, initial, analyze = runAnalysis) {
  const original = typeof initial?.finalAnswer === 'string' ? initial.finalAnswer.trim().slice(0, 16000) : '';
  if (repeatedToolFailureReason(original, initial?.deniedTools)) {
    return { title: topic.title,
      summary: 'A investigação foi interrompida por falhas repetidas de ferramentas; não há evidência suficiente para avaliar este tema.',
    findings: [], reportText: appendToolFailureEvidence(original || 'A avaliação terminou após uma ou mais chamadas de ferramentas recusadas.',
        initial?.toolFailures || [], initial?.deniedTools || [], initial?.toolCalls || [], initial?.toolFailureCount || 0),
      errorCode: 'analysis_tool_failures' };
  }
  let parsed = parseScheduledReport(original, topic, { rawText: original });
  if (!parsed.errorCode) return { ...parsed, reportText: appendToolFailureEvidence(parsed.reportText,
    initial?.toolFailures || [], initial?.deniedTools || [], initial?.toolCalls || [], initial?.toolFailureCount || 0) };
  const repairPrompt = scheduledReportRepairPrompt(topic, original);
  if (!repairPrompt) return { ...parsed, summary: 'Resposta original inválida ou demasiado longa para uma correção segura.' };
  let correction = '';
  try {
    const repaired = await analyze(repairPrompt, {
      timeoutOverrideMs: 20 * 60 * 1000, scheduledTopicId: topic.id, repairMode: true,
    });
    correction = typeof repaired?.finalAnswer === 'string' ? repaired.finalAnswer.trim() : '';
    const corrected = correction.length <= 12000
      ? parseScheduledReport(correction, topic, { rawText: correction })
      : { errorCode: 'analysis_response_invalid' };
    if (!corrected.errorCode) {
      return { ...corrected, reportText: boundedRepairReportText(original, correction) };
    }
  } catch (error) {
    const safe = sanitizeSdkError(error);
    console.error(`scheduled_analysis_repair_failed:${topic.id}:${safe.name}`);
  }
  return { ...parsed, reportText: boundedRepairReportText(original, correction),
    summary: 'A resposta original e a única tentativa de correção não produziram um relatório válido.' };
}

// END scheduled-report-parsing

// BEGIN report-delivery-outbox
const deliveryOutbox = join(cwd, 'report-delivery-outbox');

function scheduledDeliveryId(topicId, scheduledFor) {
  const hex = createHash('sha256').update(`${topicId}:${scheduledFor}`).digest('hex').slice(0, 32).split('');
  hex[12] = '5';
  hex[16] = '8';
  const value = hex.join('');
  return `${value.slice(0, 8)}-${value.slice(8, 12)}-${value.slice(12, 16)}-${value.slice(16, 20)}-${value.slice(20)}`;
}

async function persistDeliveryRecord(record) {
  await mkdir(deliveryOutbox, { recursive: true, mode: 0o700 });
  const directory = await lstat(deliveryOutbox);
  if (!directory.isDirectory() || directory.isSymbolicLink()) throw new Error('delivery_outbox_directory_invalid');
  const target = join(deliveryOutbox, `${record.id}.json`);
  const temporary = join(deliveryOutbox, `.${record.id}.${randomUUID()}.tmp`);
  const file = await open(temporary, 'wx', 0o600);
  try { await file.writeFile(`${JSON.stringify(record)}\n`, 'utf8'); await file.sync(); }
  finally { await file.close(); }
  try { await rename(temporary, target); }
  catch (error) { await unlink(temporary).catch(() => {}); throw error; }
  const entries = await readdir(deliveryOutbox, { withFileTypes: true });
  const records = [];
  for (const entry of entries) {
    if (!entry.isFile() || !/^[0-9a-f-]{36}\.json$/i.test(entry.name)) continue;
    const path = join(deliveryOutbox, entry.name);
    const info = await stat(path).catch(() => null);
    if (info) records.push({ path, mtimeMs: info.mtimeMs });
  }
  records.sort((a, b) => b.mtimeMs - a.mtimeMs);
  for (const old of records.slice(200)) await unlink(old.path).catch(() => {});
}

async function submitDeliveryFailure(record) {
  const response = await fetch(`${base}/analysis-delivery-failures`, {
    method: 'POST',
    headers: { Authorization: `Bearer ${process.env.SOLARMINER_INTELLIGENCE_TOKEN}`,
      'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify({ id: record.id, topic_id: record.topic_id,
      scheduled_for_utc: record.scheduled_for_utc, attempted_at: record.attempted_at,
      request_sha256: record.request_sha256, submitted_payload: record.submitted_payload,
      gateway_http_status: record.gateway_http_status, gateway_response: record.gateway_response,
      error_code: record.error_code }),
    signal: AbortSignal.timeout(15000),
  });
  if (!response.ok) throw new Error(`analysis_delivery_diagnostic_failed_${response.status}`);
  return response.json();
}

async function flushDeliveryOutbox() {
  const entries = await readdir(deliveryOutbox, { withFileTypes: true }).catch(error => {
    if (error?.code === 'ENOENT') return [];
    throw error;
  });
  for (const entry of entries) {
    if (!entry.isFile() || !/^[0-9a-f-]{36}\.json$/i.test(entry.name)) continue;
    const file = join(deliveryOutbox, entry.name);
    try {
      const record = JSON.parse(await readFile(file, 'utf8'));
      if (record.delivery_status === 'accepted') { await unlink(file).catch(() => {}); continue; }
      await submitDeliveryFailure(record);
      await unlink(file).catch(() => {});
    } catch (error) {
      console.error(`scheduled_analysis_delivery_outbox_retry_failed:${String(error?.message || 'unknown').slice(0, 80)}`);
    }
  }
}
// END report-delivery-outbox
async function runScheduledAnalysis(topic, scheduledFor, { skipReason = '' } = {}) {
  let payload;
  let baseCommit = '';
  if (!skipReason) {
    try { baseCommit = await readSourceBaseCommit(); }
    catch (error) { console.error(`analysis_source_commit_unavailable:${String(error?.message || 'unknown').slice(0, 80)}`); }
  }
  try {
    if (skipReason) throw Object.assign(new Error(skipReason), { skipReason });
    const report = await runAnalysis(
      `Avalia apenas “${topic.title}”. Passos: (1) consulta uma vez o histórico persistido de até 168 horas; (2) lista o código da versão Gateway devolvida e lê no máximo dois blocos dos ficheiros estritamente relevantes; (3) compara o comportamento esperado pelo código com os dados e erros observados. Não alteres código, configuração, serviços ou dispositivos. Cita a fonte e a data em cada evidência. Não inventes causas, ficheiros, métricas ou testes; se faltarem dados, explica a lacuna e devolve findings vazio. Produz no máximo três achados concretos com observação, sugestão e evidências. A resposta tem de ser apenas JSON válido neste formato: {"title":"título","summary":"resumo","findings":[{"title":"achado","observed":"facto observado","suggestion":"alteração testável","evidence":["fonte e data"],"files":[],"test_plan":"validação proposta"}]}. Exemplo válido quando não há evidência suficiente: {"title":"${topic.title}","summary":"Não foi possível concluir: o histórico consultado não contém evidência suficiente.","findings":[]}`,
      { timeoutOverrideMs: 2 * 60 * 60 * 1000, scheduledTopicId: topic.id },
    );
    const parsed = await prepareScheduledReport(topic, report);
    payload = { title: parsed.title, summary: parsed.summary || 'Avaliação concluída.',
      report_text: parsed.reportText, findings: parsed.findings,
      status: parsed.errorCode ? 'failed' : parsed.findings.length ? 'completed' : 'no_findings',
      error_code: parsed.errorCode || '' };
  } catch (error) {
    const reason = error?.skipReason || (error?.errorCode === 'analysis_tool_failures' ? 'analysis_tool_failures'
      : error?.errorCode === 'SDK_TIMEOUT' || /timeout|timed.?out/i.test(String(error?.message || ''))
        ? 'analysis_timeout' : error?.message === 'analysis_busy' ? 'analysis_busy' : 'analysis_failed');
    payload = { title: topic.title, summary: `A avaliação não foi concluída. Motivo: ${reason}.`,
      report_text: appendToolFailureEvidence(`A avaliação agendada não foi concluída. Motivo registado: ${reason}.`,
        error?.toolFailures || [], error?.deniedTools || (error?.errorCode === 'analysis_tool_failures' ? ['ferramenta recusada ou interrompida'] : []),
        error?.toolCalls || [], error?.toolFailureCount || 0), findings: [],
      status: ['analysis_busy', 'analysis_schedule_missed'].includes(reason) ? 'skipped' : 'failed', error_code: reason };
  }
  const scheduledForText = scheduledFor.toISOString();
  const id = scheduledDeliveryId(topic.id, scheduledForText);
  const submittedPayload = JSON.stringify({ topic_id: topic.id, scheduled_for_utc: scheduledForText,
    ...payload, base_commit: baseCommit });
  const record = { id, topic_id: topic.id, scheduled_for_utc: scheduledForText,
    attempted_at: new Date().toISOString(), request_sha256: createHash('sha256').update(submittedPayload).digest('hex'),
    submitted_payload: submittedPayload, gateway_http_status: null,
    gateway_response: 'The report request was sent; the Gateway outcome is not yet confirmed.',
    error_code: 'delivery_outcome_unknown',
    delivery_status: 'sending' };
  await persistDeliveryRecord(record);
  let response;
  try {
    response = await fetch(`${base}/analyses`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${process.env.SOLARMINER_INTELLIGENCE_TOKEN}`,
        'Content-Type': 'application/json', Accept: 'application/json' },
      body: submittedPayload, signal: AbortSignal.timeout(35000),
    });
  } catch (error) {
    record.error_code = sanitizeSdkError(error).name || 'gateway_transport_failed';
    record.gateway_response = sanitizeSdkError(error).message.slice(0, 4000);
    record.delivery_status = 'transport_failed';
    await persistDeliveryRecord(record);
    try {
      const saved = await submitDeliveryFailure(record);
      record.delivery_status = 'recorded';
      record.delivery_diagnostic_id = saved.delivery_id;
      await persistDeliveryRecord(record);
      await unlink(join(deliveryOutbox, `${id}.json`)).catch(() => {});
      return { status: 'failed', delivery_failure_recorded: true, delivery_id: saved.delivery_id };
    } catch (diagnosticError) {
      console.error(`scheduled_analysis_delivery_not_confirmed:${topic.id}:${String(diagnosticError?.message || 'unknown').slice(0, 80)}`);
      throw new Error('analysis_store_transport_failed');
    }
  }
  const responseText = await response.text().catch(() => '');
  if (!response.ok) {
    record.gateway_http_status = response.status;
    record.gateway_response = responseText.slice(0, 4000);
    record.error_code = `gateway_rejected_${response.status}`;
    record.delivery_status = 'rejected';
    await persistDeliveryRecord(record);
    try {
      const saved = await submitDeliveryFailure(record);
      await unlink(join(deliveryOutbox, `${id}.json`)).catch(() => {});
      return { status: 'failed', delivery_failure_recorded: true, delivery_id: saved.delivery_id };
    } catch (error) {
      console.error(`scheduled_analysis_delivery_not_confirmed:${topic.id}:${String(error?.message || 'unknown').slice(0, 80)}`);
      throw new Error(`analysis_store_failed_${response.status}`);
    }
  }
  record.delivery_status = 'accepted';
  await persistDeliveryRecord(record);
  await unlink(join(deliveryOutbox, `${id}.json`)).catch(() => {});
  return responseText ? JSON.parse(responseText) : { status: 'accepted' };
}

async function runDueAnalysisSlot(now = new Date()) {
  await flushDeliveryOutbox().catch(error => console.error(`scheduled_analysis_outbox_failed:${String(error?.message || 'unknown').slice(0, 80)}`));
  scheduledAnalysisStatus.state = 'checking';
  scheduledAnalysisStatus.last_check_at = now.toISOString();
  scheduledAnalysisStatus.last_error_code = null;
  const schedule = await loadAnalysisSchedule();
  scheduledAnalysisStatus.state = 'standby';
  scheduledAnalysisStatus.last_successful_check_at = new Date().toISOString();
  const recorded = new Set((Array.isArray(schedule.recorded_slots) ? schedule.recorded_slots : [])
    .map(item => `${item.topic_id}:${new Date(item.scheduled_for_utc).toISOString()}`));
  const enabled = new Map((Array.isArray(schedule.analyses) ? schedule.analyses : []).map(item => [item.id, item.enabled === true]));
  for (const topic of analysisTopics) {
    const scheduledFor = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate(), topic.hour, 5));
    if (scheduledFor > now) continue;
    const slotKey = `${topic.id}:${scheduledFor.toISOString()}`;
    if (processedAnalysisSlots.has(slotKey) || recorded.has(slotKey)) continue;
    processedAnalysisSlots.add(slotKey);
    if (processedAnalysisSlots.size > 48) processedAnalysisSlots.delete(processedAnalysisSlots.values().next().value);
    if (!enabled.get(topic.id)) continue;
    if (now - scheduledFor >= 2 * 60 * 60 * 1000) {
      try {
        await runScheduledAnalysis(topic, scheduledFor, { skipReason: 'analysis_schedule_missed' });
        scheduledAnalysisStatus.last_run_at = new Date().toISOString();
      }
      catch (error) { console.error(`scheduled_analysis_skip_record_failed:${String(error?.message || 'unknown').slice(0, 80)}`); }
      continue;
    }
    if (active) {
      console.error(`scheduled_analysis_skipped_busy:${topic.id}`);
      try {
        await runScheduledAnalysis(topic, scheduledFor);
        scheduledAnalysisStatus.last_run_at = new Date().toISOString();
      }
      catch (error) { console.error(`scheduled_analysis_skip_record_failed:${String(error?.message || 'unknown').slice(0, 80)}`); }
      continue;
    }
    scheduledAnalysisStatus.state = 'running';
    scheduledAnalysisStatus.current_topic_id = topic.id;
    scheduledAnalysisStatus.current_scheduled_for_utc = scheduledFor.toISOString();
    scheduledAnalysisStatus.analysis_started_at = new Date().toISOString();
    try {
      await runScheduledAnalysis(topic, scheduledFor);
      scheduledAnalysisStatus.last_run_at = new Date().toISOString();
      scheduledAnalysisStatus.state = 'standby';
    } catch (error) {
      const code = String(error?.message || 'scheduled_analysis_failed');
      scheduledAnalysisStatus.state = 'error';
      scheduledAnalysisStatus.last_error_code = /^[a-z0-9_]{1,80}$/.test(code) ? code : 'scheduled_analysis_failed';
      console.error(`scheduled_analysis_failed:${topic.id}:${code.slice(0, 80)}`);
    } finally {
      scheduledAnalysisStatus.current_topic_id = null;
      scheduledAnalysisStatus.current_scheduled_for_utc = null;
      scheduledAnalysisStatus.analysis_started_at = null;
    }
    return;
  }
}

function scheduleAnalysisChecks() {
  const timer = setTimeout(async () => {
    try { await runDueAnalysisSlot(); }
    catch (error) {
      const code = String(error?.message || 'analysis_schedule_check_failed');
      scheduledAnalysisStatus.state = 'error';
      scheduledAnalysisStatus.last_error_code = /^[a-z0-9_]{1,80}$/.test(code) ? code : 'analysis_schedule_check_failed';
      console.error(`analysis_schedule_check_failed:${code.slice(0, 80)}`);
    }
    finally { scheduleAnalysisChecks(); }
  }, 15000);
  timer.unref();
}

async function gitWorkspace(args) {
  return execFile(process.env.SOLARMINER_GIT || '/usr/bin/git', args, {
    cwd: developmentWorkspace, timeout: 20000, maxBuffer: 8 * 1024 * 1024,
    env: { PATH: process.env.PATH || '/usr/bin:/bin', HOME: process.env.HOME || '/var/lib/solarminer-intelligence/home',
      GIT_TERMINAL_PROMPT: '0' },
  });
}

// BEGIN workspace-change-parsing
function parseWorkspaceChanges(statusOutput) {
  const changes = [];
  for (const raw of statusOutput.split('\0').filter(Boolean)) {
    const status = raw.slice(0, 2).trim();
    const filename = raw.slice(3).replaceAll('\\', '/');
    const candidatePrefix = 'solarminer-gateway-code02-v0.6.9-candidate/';
    const standalonePrefix = 'the-solar-miner-pwa-v0.5.7-candidate/';
    const candidatePath = filename.startsWith(candidatePrefix) ? filename.slice(candidatePrefix.length) : '';
    const isCandidateFile = candidatePath && /^(?:src|web\/pwa|tools\/solarminer_intelligence_mcp|tests|packaging|docs)\//.test(candidatePath);
    const standalonePath = filename.startsWith(standalonePrefix) ? filename.slice(standalonePrefix.length) : '';
    const isStandalonePwaFile = /^(?:package\.json|index\.html|service-worker\.js|tests\/(?:first-owner-onboarding|owner-usb-access|gateway-auth-cache|user-automations)\.test\.js|CHANGELOG_V\d+\.md)$/.test(standalonePath);
    if (!filename || !['M', 'A', 'D', '??'].includes(status)) throw new Error('workspace_change_type_not_allowed');
    if ((!isCandidateFile && !isStandalonePwaFile) ||
        filename.split('/').some(part => !part || part === '..' || part === '.git' || part === '.github')) {
      throw new Error('workspace_change_path_not_allowed');
    }
    changes.push({ path: filename, workspace_path: filename,
      status: status === '??' || status === 'A' ? 'added' : status === 'D' ? 'removed' : 'modified' });
  }
  if (!changes.length || changes.length > 64 || new Set(changes.map(item => item.path)).size !== changes.length) {
    throw new Error('workspace_change_count_invalid');
  }
  return changes;
}
// END workspace-change-parsing

async function bumpReleaseVersions() {
  const read = async relativePath => {
    const resolved = await repositoryRelativePath(relativePath);
    if (!resolved) throw new Error('release_metadata_path_invalid');
    return readFile(resolved.target, 'utf8');
  };
  const write = async (relativePath, content) => {
    const resolved = await repositoryRelativePath(relativePath);
    if (!resolved) throw new Error('release_metadata_path_invalid');
    await writeFile(resolved.target, content, 'utf8');
  };
  const increment = value => {
    const match = /^(\d+)\.(\d+)\.(\d+)$/.exec(value);
    if (!match) throw new Error('release_version_invalid');
    return `${match[1]}.${match[2]}.${Number(match[3]) + 1}`;
  };
  const gatewayControl = 'solarminer-gateway-code02-v0.6.9-candidate/packaging/control';
  const gatewayText = await read(gatewayControl);
  const gatewayMatch = /^Version: (\d+\.\d+\.\d+)$/m.exec(gatewayText);
  if (!gatewayMatch) throw new Error('gateway_release_version_missing');
  const gatewayOld = gatewayMatch[1], gatewayNew = increment(gatewayOld);
  const gatewayFiles = [gatewayControl,
    'solarminer-gateway-code02-v0.6.9-candidate/src/solarminer_gateway/app.py',
    'solarminer-gateway-code02-v0.6.9-candidate/packaging/solarminer-error-report.service',
    'solarminer-gateway-code02-v0.6.9-candidate/packaging/repair-existing-from-usb.sh',
    'solarminer-gateway-code02-v0.6.9-candidate/packaging/solarminer-gateway.service',
    'solarminer-gateway-code02-v0.6.9-candidate/packaging/solarminer-update-failure-report.service',
    'solarminer-gateway-code02-v0.6.9-candidate/packaging/intelligence-runtime/package.json',
    'solarminer-gateway-code02-v0.6.9-candidate/packaging/intelligence-runtime/package-lock.json',
    'solarminer-gateway-code02-v0.6.9-candidate/packaging/USB_INSTALL_README.txt',
    'solarminer-gateway-code02-v0.6.9-candidate/packaging/USB_REPAIR_README.txt',
    'solarminer-gateway-code02-v0.6.9-candidate/tests/test_packaging_postinst.py'];
  for (const file of gatewayFiles) {
    const content = await read(file);
    if (!content.includes(gatewayOld)) throw new Error('gateway_release_version_mismatch');
    await write(file, content.replaceAll(gatewayOld, gatewayNew));
  }
  const buildScriptPath = 'solarminer-gateway-code02-v0.6.9-candidate/packaging/build-deb.sh';
  const buildScript = await read(buildScriptPath);
  const oldChangelog = `cp "$ROOT/docs/CHANGELOG_V${gatewayOld.replaceAll('.', '')}.md" "$STAGE/usr/share/doc/solarminer-gateway/CHANGELOG_V${gatewayOld.replaceAll('.', '')}.md"`;
  const newChangelog = `cp "$ROOT/docs/CHANGELOG_V${gatewayNew.replaceAll('.', '')}.md" "$STAGE/usr/share/doc/solarminer-gateway/CHANGELOG_V${gatewayNew.replaceAll('.', '')}.md"`;
  if (!buildScript.includes(oldChangelog)) throw new Error('gateway_changelog_package_rule_missing');
  await write(buildScriptPath, buildScript.includes(newChangelog) ? buildScript : buildScript.replace(oldChangelog, `${oldChangelog}\n${newChangelog}`));
  const embeddedPackage = 'solarminer-gateway-code02-v0.6.9-candidate/web/pwa/package.json';
  const standalonePackage = 'the-solar-miner-pwa-v0.5.7-candidate/package.json';
  const readPackageVersion = async file => {
    const parsed = JSON.parse(await read(file));
    if (typeof parsed.version !== 'string') throw new Error('pwa_release_version_missing');
    return parsed.version;
  };
  const embeddedOld = await readPackageVersion(embeddedPackage), embeddedNew = increment(embeddedOld);
  const standaloneOld = await readPackageVersion(standalonePackage), standaloneNew = increment(standaloneOld);
  const embeddedFiles = [embeddedPackage,
    'solarminer-gateway-code02-v0.6.9-candidate/web/pwa/index.html',
    'solarminer-gateway-code02-v0.6.9-candidate/web/pwa/manifest.webmanifest',
    'solarminer-gateway-code02-v0.6.9-candidate/web/pwa/service-worker.js',
    'solarminer-gateway-code02-v0.6.9-candidate/web/pwa/tests/first-owner-onboarding.test.js',
    'solarminer-gateway-code02-v0.6.9-candidate/web/pwa/tests/owner-usb-access.test.js',
    'solarminer-gateway-code02-v0.6.9-candidate/web/pwa/tests/gateway-auth-cache.test.js',
    'solarminer-gateway-code02-v0.6.9-candidate/web/pwa/tests/home-startup-cache.test.js',
    'the-solar-miner-pwa-v0.5.7-candidate/tests/user-automations.test.js'];
  const standaloneFiles = [standalonePackage,
    'the-solar-miner-pwa-v0.5.7-candidate/index.html',
    'the-solar-miner-pwa-v0.5.7-candidate/service-worker.js',
    'the-solar-miner-pwa-v0.5.7-candidate/tests/first-owner-onboarding.test.js',
    'the-solar-miner-pwa-v0.5.7-candidate/tests/owner-usb-access.test.js',
    'the-solar-miner-pwa-v0.5.7-candidate/tests/gateway-auth-cache.test.js'];
  for (const [files, oldVersion, newVersion] of [[embeddedFiles, embeddedOld, embeddedNew],
    [standaloneFiles, standaloneOld, standaloneNew]]) {
    for (const file of files) {
      const content = await read(file);
      const escapedOld = oldVersion.replaceAll('.', '\\.');
      const escapedNew = newVersion.replaceAll('.', '\\.');
      if (!content.includes(oldVersion) && !content.includes(escapedOld)) throw new Error('pwa_release_version_mismatch');
      await write(file, content.replaceAll(oldVersion, newVersion).replaceAll(escapedOld, escapedNew));
    }
  }
  await write(`solarminer-gateway-code02-v0.6.9-candidate/docs/CHANGELOG_V${gatewayNew.replaceAll('.', '')}.md`,
    `# Gateway ${gatewayNew} / Owner PWA ${embeddedNew}\n\n- Apply the selected, locally validated Intelligence changes.\n- Publish only after GitHub CI, release signing and PWA deployment succeed.\n`);
  await write(`solarminer-gateway-code02-v0.6.9-candidate/web/pwa/CHANGELOG_V${embeddedNew.replaceAll('.', '')}.md`,
    `# Owner PWA ${embeddedNew}\n\n- Refresh the PWA cache for the paired Gateway release.\n`);
  await write(`the-solar-miner-pwa-v0.5.7-candidate/CHANGELOG_V${standaloneNew.replaceAll('.', '')}.md`,
    `# Owner PWA ${standaloneNew}\n\n- Refresh the standalone PWA cache for the paired Gateway release.\n`);
}

async function validateWorkspaceSuite(suite) {
  const response = await fetch(`${base}/workspace-tests`, {
    method: 'POST',
    headers: { Authorization: `Bearer ${process.env.SOLARMINER_INTELLIGENCE_TOKEN}`,
      'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify({ suite }), signal: AbortSignal.timeout(650000),
  });
  const result = await response.json().catch(() => ({}));
  if (!response.ok || result.status !== 'passed') throw new Error(`isolated_${suite}_tests_failed`);
  return result;
}

async function prepareSelectedProposals(body) {
  if (!body || !/^[0-9a-f-]{36}$/i.test(body.batch_id || '') || !/^[0-9a-f]{40}$/.test(body.base_commit || '') ||
      !Array.isArray(body.proposals) || body.proposals.length < 1 || body.proposals.length > 72) {
    throw new Error('apply_proposals_request_invalid');
  }
  for (const item of body.proposals) {
    if (!item || !/^[0-9a-f-]{36}$/i.test(item.id || '') ||
        ['title', 'observed', 'suggestion'].some(key => typeof item[key] !== 'string' || !item[key].trim() || item[key].length > 4000) ||
        !Array.isArray(item.files) || item.files.length > 24) throw new Error('apply_proposal_invalid');
  }
  const remoteCommit = await readSourceBaseCommit();
  const { stdout: localCommit } = await gitWorkspace(['rev-parse', 'HEAD']);
  if (localCommit.trim().toLowerCase() !== body.base_commit || remoteCommit !== body.base_commit) {
    throw new Error('github_source_base_changed');
  }
  const { stdout: before } = await gitWorkspace(['-c', 'status.relativePaths=false', 'status', '--porcelain=v1', '-z', '--untracked-files=all']);
  if (before) throw new Error('development_workspace_not_clean');
  const prompt = `Aplica apenas as propostas selecionadas abaixo ao checkout atual, cuja revisão foi verificada. Confirma cada achado contra o código; ignora propostas sem evidência suficiente e assinala isso na resposta. Faz alterações mínimas e coerentes, acrescenta testes de regressão novos quando necessário e não edites workflows, metadados de release, assinaturas, credenciais, bases de dados nem serviços em produção. Não publiques nem faças commit. Usa os utilitários de ficheiros do checkout. No final resume o que alteraste e os testes que executaste, sem inventar resultados.\n\nLote aprovado pelo Owner:\n${JSON.stringify(body.proposals)}`;
  if (prompt.length > 64000) throw new Error('selected_proposals_too_large');
  try {
    await runAnalysis(prompt, { development: true, provider: 'ollama', timeoutOverrideMs: 2 * 60 * 60 * 1000 });
    const { stdout: authored } = await gitWorkspace(['-c', 'status.relativePaths=false', 'status', '--porcelain=v1', '-z', '--untracked-files=all']);
    if (parseWorkspaceChanges(authored).length > 40) throw new Error('workspace_change_count_invalid');
    await bumpReleaseVersions();
    const { stdout: after } = await gitWorkspace(['-c', 'status.relativePaths=false', 'status', '--porcelain=v1', '-z', '--untracked-files=all']);
    const changes = parseWorkspaceChanges(after);
    let total = 0;
    for (const item of changes) {
      const workspacePath = item.workspace_path;
      delete item.workspace_path;
      if (item.status === 'removed') { item.content = null; continue; }
      const file = await repositoryRelativePath(workspacePath);
      if (!file) throw new Error('workspace_change_path_not_allowed');
      const content = await readFile(file.target, 'utf8');
      total += Buffer.byteLength(content, 'utf8');
      if (content.includes('\0') || total > 4_000_000) throw new Error('workspace_change_content_invalid');
      item.content = content;
    }
    const testSuites = ['gateway-python', 'intelligence', 'pwa'];
    for (const suite of testSuites) await validateWorkspaceSuite(suite);
    return { status: 'validated', batch_id: body.batch_id, base_commit: body.base_commit, changes,
      proposals: body.proposals.map(({ id, title }) => ({ id, title })), test_suites: testSuites };
  } finally {
    try {
      await gitWorkspace(['reset', '--hard', body.base_commit]);
      await gitWorkspace(['clean', '-fd']);
    } catch (error) {
      console.error(`intelligence_workspace_cleanup_failed:${sanitizeSdkError(error).name}`);
      throw new Error('development_workspace_cleanup_failed');
    }
  }
}

const server = http.createServer(async (request, response) => {
  if (request.method === 'GET' && request.url === '/health') {
    const local = await localModelStatus();
    return send(response, 200, {
      status: 'ok', agent: 'OpenClaude', default_provider: 'ollama',
      ollama: local,
      openai_configured: Boolean(process.env.OPENAI_API_KEY && process.env.OPENAI_MODEL),
      configured: Boolean(process.env.SOLARMINER_INTELLIGENCE_TOKEN && local.runtime === 'available' && local.installed),
      busy: active,
      scheduler: { ...scheduledAnalysisStatus },
    });
  }
  const diagnosticMatch = request.method === 'GET' && request.url.match(/^\/v1\/diagnostics\/([0-9a-f-]{36})$/i);
  if (diagnosticMatch) {
    const expected = process.env.SOLARMINER_INTELLIGENCE_LOCAL_TOKEN || '';
    const supplied = request.headers.authorization?.startsWith('Bearer ') ? request.headers.authorization.slice(7) : '';
    if (!expected || supplied !== expected) return send(response, 401, { error: 'unauthorized' });
    return send(response, 200, requestDiagnosticSnapshot(diagnosticMatch[1]));
  }
  if (request.method === 'POST' && request.url === '/v1/apply-proposals') {
    const expected = process.env.SOLARMINER_INTELLIGENCE_LOCAL_TOKEN || '';
    const supplied = request.headers.authorization?.startsWith('Bearer ') ? request.headers.authorization.slice(7) : '';
    if (!expected || supplied !== expected) return send(response, 401, { error: 'unauthorized' });
    try {
      const body = await readBody(request, 96_000);
      const result = await prepareSelectedProposals(body);
      const publishResponse = await fetch(`${base}/source-updates`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${process.env.SOLARMINER_INTELLIGENCE_TOKEN}`,
          'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify(result), signal: AbortSignal.timeout(90000),
      });
      const published = await publishResponse.json().catch(() => ({}));
      if (!publishResponse.ok || published.status !== 'submitted') {
        return send(response, publishResponse.status === 409 ? 409 : 502,
          { error: typeof published.error === 'string' ? published.error : 'github_update_submission_failed' });
      }
      return send(response, 200, published);
    } catch (error) {
      const known = new Set(['apply_proposals_request_invalid', 'apply_proposal_invalid', 'github_source_base_changed',
        'development_workspace_not_clean', 'development_workspace_cleanup_failed', 'analysis_busy', 'analysis_timeout', 'analysis_hourly_limit_reached',
        'workspace_change_type_not_allowed', 'workspace_change_path_not_allowed', 'workspace_change_count_invalid',
        'workspace_change_content_invalid', 'selected_proposals_too_large', 'isolated_gateway-python_tests_failed',
        'isolated_intelligence_tests_failed', 'isolated_pwa_tests_failed', 'analysis_returned_no_text', 'development_workspace_unavailable']);
      const reason = typeof error?.message === 'string' && known.has(error.message) ? error.message : 'intelligence_batch_validation_failed';
      const status = ['github_source_base_changed', 'development_workspace_not_clean'].includes(reason) ? 409
        : reason === 'analysis_timeout' ? 504 : 502;
      return send(response, status, { error: reason });
    }
  }
  if (request.method !== 'POST' || !['/v1/analyze', '/v1/develop'].includes(request.url)) return send(response, 404, { error: 'not_found' });
  const development = request.url === '/v1/develop';
  const rawDiagnosticId = request.headers['x-solarminer-diagnostic-id'];
  const diagnosticId = typeof rawDiagnosticId === 'string' && /^[0-9a-f-]{36}$/i.test(rawDiagnosticId)
    ? rawDiagnosticId : null;
  updateRequestDiagnostic(diagnosticId, { stage: 'agent_received' });
  const expected = process.env.SOLARMINER_INTELLIGENCE_LOCAL_TOKEN || '';
  const supplied = request.headers.authorization?.startsWith('Bearer ') ? request.headers.authorization.slice(7) : '';
  if (!expected || supplied !== expected) {
    updateRequestDiagnostic(diagnosticId, { stage: 'agent_authentication', state: 'failed', errorType: 'AuthenticationError' });
    return send(response, 401, { error: 'unauthorized' });
  }
  updateRequestDiagnostic(diagnosticId, { stage: 'agent_authenticated' });
  try {
    updateRequestDiagnostic(diagnosticId, { stage: 'agent_reading_prompt' });
    const body = await readBody(request);
    const prompt = body?.prompt;
    if (typeof prompt !== 'string' || !prompt.trim() || prompt.length > 8000) {
      updateRequestDiagnostic(diagnosticId, { stage: 'agent_prompt_validation', state: 'failed', errorType: 'ValidationError' });
      return send(response, 422, { error: 'prompt_must_be_1_to_8000_characters' });
    }
    const provider = development ? 'ollama' : (body?.provider === undefined ? 'ollama' : body.provider);
    updateRequestDiagnostic(diagnosticId, { stage: 'agent_prompt_received' });
    appendRequestDiagnosticEvent(diagnosticId, 'agent_prompt_received', {
      ...(TRACE_CONTENT_PREVIEWS ? { content_preview: prompt.trim().slice(0, 240) } : {}),
    });
    const result = await runAnalysis(prompt.trim(), { development, provider, diagnosticId });
    updateRequestDiagnostic(diagnosticId, { stage: 'agent_response_ready', state: 'completed' });
    return send(response, 200, result);
  } catch (error) {
    const known = new Set([
      'openai_credential_not_configured', 'openai_model_not_configured', 'solarminer_service_credential_not_configured', 'provider_invalid',
      'ollama_runtime_unavailable', 'ollama_model_not_installed',
      'analysis_busy', 'analysis_hourly_limit_reached', 'request_too_large',
      'analysis_returned_no_text', 'analysis_timeout', 'resident_session_id_invalid', 'development_workspace_unavailable',
    ]);
    const timedOut = error?.name === 'AbortError' || error?.code === 'ABORT_ERR';
    const raw = timedOut ? 'analysis_timeout' : String(error?.message || 'analysis_failed');
    const errorType = raw === 'analysis_returned_no_text' ? 'EmptyAssistantResponse'
      : typeof error?.name === 'string' && /^[A-Za-z][A-Za-z0-9]{0,63}$/.test(error.name)
        ? error.name : 'Error';
    const errorCode = typeof error?.code === 'string' && /^[A-Z0-9_]{1,32}$/.test(error.code)
      ? error.code : null;
    const permissionDenied = errorType === 'PermissionError' || errorCode === 'EACCES' || errorCode === 'EPERM';
    const message = permissionDenied ? 'intelligence_permission_denied'
      : known.has(raw) ? raw : 'provider_or_agent_request_failed';
    const providerHttpStatus = Number.isInteger(error?.status) && error.status >= 400 && error.status <= 599
      ? error.status : null;
    updateRequestDiagnostic(diagnosticId, { state: 'failed', errorType,
      errorCode: permissionDenied ? errorCode : null, providerHttpStatus });
    // Keep the diagnosis useful without logging prompts, paths, environment,
    // credentials or raw SDK exception text.
    console.error(JSON.stringify({ event: 'intelligence_analysis_failed', stage: 'openclaude_query',
      error_type: errorType, error_code: permissionDenied ? errorCode : null, reason: message }));
    const status = message === 'openai_credential_not_configured' || message === 'openai_model_not_configured' ||
      message === 'ollama_runtime_unavailable' || message === 'ollama_model_not_installed' ||
      message === 'solarminer_service_credential_not_configured' || message === 'intelligence_permission_denied' ? 503
      : message === 'analysis_timeout' ? 504
      : message === 'analysis_busy' || message === 'analysis_hourly_limit_reached' ? 429
      : message === 'request_too_large' ? 413 : 502;
    return send(response, status, { error: message.slice(0, 120), error_type: errorType,
      ...(permissionDenied && errorCode ? { error_code: errorCode } : {}) });
  }
});

server.requestTimeout = 130000;
server.headersTimeout = 5000;
server.listen(port, host);
scheduleAnalysisChecks();
