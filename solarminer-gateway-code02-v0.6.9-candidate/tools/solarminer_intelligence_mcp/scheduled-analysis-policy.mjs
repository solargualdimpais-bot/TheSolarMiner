// Keep scheduled analysis inputs relevant to one theme and within the configured
// Ollama context. Interactive Intelligence requests retain the full read-only toolset.
const TOPIC_TOOLS = Object.freeze({
  readings: ['solarminer_topic_history', 'solarminer_source_code'],
  solar_forecast: ['solarminer_topic_history', 'solarminer_source_code'],
  gateway_communication: ['solarminer_topic_history', 'solarminer_source_code'],
  automations: ['solarminer_topic_history', 'solarminer_source_code'],
  software_quality: ['solarminer_topic_history', 'solarminer_source_code'],
  surplus_management: ['solarminer_topic_history', 'solarminer_source_code'],
});

// The Ollama context is 8,192 tokens. Keep MCP evidence deliberately small so
// the prompt, schemas, two evidence responses and final JSON retain headroom.
export const MAX_SCHEDULED_TOOL_RESULT_CHARS = 4000;
export const MAX_SCHEDULED_SESSION_RESULT_CHARS = 6000;

function serializedSize(value) {
  try { return JSON.stringify(value).length; } catch { return Number.MAX_SAFE_INTEGER; }
}

function findLargestArray(value, path = '$', candidates = []) {
  if (Array.isArray(value)) {
    if (value.length > 1) candidates.push({ value, path, size: serializedSize(value) });
    value.forEach((item, index) => findLargestArray(item, `${path}[${index}]`, candidates));
  } else if (value && typeof value === 'object') {
    for (const [key, item] of Object.entries(value)) findLargestArray(item, `${path}.${key}`, candidates);
  }
  return candidates;
}

function findLargestString(value, path = '$', candidates = []) {
  if (Array.isArray(value)) value.forEach((item, index) => findLargestString(item, `${path}[${index}]`, candidates));
  else if (value && typeof value === 'object') {
    for (const [key, item] of Object.entries(value)) {
      if (typeof item === 'string' && item.length > 240) candidates.push({ parent: value, key, value: item, path: `${path}.${key}` });
      else findLargestString(item, `${path}.${key}`, candidates);
    }
  }
}

// Bound scheduled MCP output by serialized size, not just record counts: one
// unusually large diagnostic or source field can otherwise consume the model's
// entire context. Keep JSON valid and make every omission explicit.
export function boundScheduledToolResult(value, maxChars = MAX_SCHEDULED_TOOL_RESULT_CHARS) {
  if (!value || typeof value !== 'object' || !Number.isInteger(maxChars) || maxChars < 1000) return value;
  let bounded = structuredClone(value);
  const truncatedPaths = [];
  while (serializedSize(bounded) > maxChars) {
    const arrays = findLargestArray(bounded).sort((a, b) => b.size - a.size);
    if (arrays.length) {
      const largest = arrays[0];
      largest.value.splice(Math.max(1, Math.ceil(largest.value.length / 2)));
      truncatedPaths.push(largest.path);
      continue;
    }
    const strings = [];
    findLargestString(bounded, '$', strings);
    strings.sort((a, b) => b.value.length - a.value.length);
    if (!strings.length) break;
    const largest = strings[0];
    const nextLength = Math.max(120, Math.floor(largest.value.length / 2));
    largest.parent[largest.key] = `${largest.value.slice(0, nextLength)}…[truncated]`;
    truncatedPaths.push(largest.path);
  }
  const metadata = bounded.analysis_input_compaction && typeof bounded.analysis_input_compaction === 'object'
    ? bounded.analysis_input_compaction : {};
  bounded.analysis_input_compaction = { ...metadata, output_character_limit: maxChars,
    output_was_truncated: truncatedPaths.length > 0, truncated_paths: [...new Set(truncatedPaths)].slice(0, 24) };
  if (serializedSize(bounded) > maxChars) {
    const root = bounded;
    bounded = { topic_id: root.topic_id, gateway_version: root.gateway_version,
      package_version: root.package_version, collected_at: root.collected_at,
      history_hours: root.history_hours, history_window: root.history_window,
      source_semantics: root.source_semantics,
      analysis_input_compaction: { output_character_limit: maxChars, output_was_truncated: true,
        truncated_paths: [...new Set(truncatedPaths)].slice(0, 24), detail_omitted_to_fit_context: true } };
  }
  return bounded;
}

// OpenClaude 0.36.0 exposes native tools unless they are explicitly denied.
// Scheduled analyses must see only the topic-scoped SolarMiner MCP tools.
export const NATIVE_TOOLS_DISALLOWED_FOR_ANALYSIS = Object.freeze([
  'Agent', 'AskUserQuestion', 'Bash', 'Brief', 'CronCreate', 'CronDelete', 'CronList',
  'Edit', 'EnterPlanMode', 'EnterWorktree', 'ExitPlanMode', 'ExitWorktree', 'Glob',
  'Grep', 'LSP', 'ListMcpResources', 'ListPeers', 'Monitor', 'NotebookEdit',
  'PowerShell', 'PushNotification', 'Read', 'ReadMcpResource', 'RepoMap', 'SendMessage',
  'SendUserFile', 'Skill', 'Sleep', 'Snip', 'SubscribePR', 'TaskCreate', 'TaskGet',
  'TaskList', 'TaskOutput', 'TaskStop', 'TaskUpdate', 'TodoWrite', 'ToolSearch',
  'VerifyPlanExecution', 'WebBrowser', 'WebFetch', 'WebSearch', 'Workflow', 'Write',
  'TeamCreate', 'TeamDelete', 'RemoteTrigger', 'SyntheticOutput',
]);

export function analysisToolRestrictions({ scheduledTopicId = null, repairMode = false } = {}) {
  if (!scheduledTopicId && !repairMode) return {};
  return { disallowedTools: [...NATIVE_TOOLS_DISALLOWED_FOR_ANALYSIS,
    ...(repairMode ? ['mcp__solarminer__*'] : [])] };
}

export function toolsForScheduledTopic(topicId, availableTools) {
  if (!topicId) return availableTools;
  const allowed = TOPIC_TOOLS[topicId];
  if (!allowed) return [];
  const names = new Set(allowed);
  return availableTools.filter(tool => names.has(tool.name));
}

export function isToolAllowedForScheduledTopic(topicId, toolName) {
  return !topicId || Boolean(TOPIC_TOOLS[topicId]?.includes(toolName));
}

function sampledSeries(values, limit = 48) {
  if (!Array.isArray(values) || values.length <= limit) return values;
  // Preserve endpoints, recent samples and local extrema so downsampling is
  // less likely to erase short production peaks or communication failures.
  const indexes = new Set([0, values.length - 1]);
  const recentStart = Math.max(0, values.length - Math.ceil(limit / 4));
  for (let index = recentStart; index < values.length; index += 1) indexes.add(index);
  const numeric = item => Number.isFinite(item) ? item
    : item && typeof item === 'object' ? Number(item.value ?? item.power_w ?? item.pv_power_w) : NaN;
  const extrema = [];
  for (let index = 1; index < values.length - 1; index += 1) {
    const prev = numeric(values[index - 1]); const current = numeric(values[index]); const next = numeric(values[index + 1]);
    if (Number.isFinite(prev) && Number.isFinite(current) && Number.isFinite(next) &&
        ((current >= prev && current >= next) || (current <= prev && current <= next))) extrema.push(index);
  }
  const remaining = Math.max(0, limit - indexes.size);
  for (const item of extrema.sort((a, b) => Math.abs(numeric(values[b])) - Math.abs(numeric(values[a]))).slice(0, remaining)) indexes.add(item);
  if (indexes.size < limit) {
    for (let index = 0; index < limit && indexes.size < limit; index += 1) {
      indexes.add(Math.round(index * (values.length - 1) / (limit - 1)));
    }
  }
  return [...indexes].sort((a, b) => a - b).slice(0, limit).map(index => values[index]);
}

function newestFirst(records) {
  return [...records].sort((a, b) => {
    const time = record => Date.parse(record?.occurred_at || record?.created_at || record?.timestamp || record?.at || '') || 0;
    return time(b) - time(a);
  });
}

function outcomeRollup(records) {
  const counts = {};
  for (const record of records) {
    const label = String(record?.outcome || record?.status || record?.severity || record?.event_type || 'unspecified').slice(0, 48);
    counts[label] = (counts[label] || 0) + 1;
  }
  return counts;
}

function compactEnergySummary(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return value;
  const config = value.configuration && typeof value.configuration === 'object' ? value.configuration : {};
  const configuration = Object.fromEntries([
    'pv_capacity_kw', 'pv_strings', 'pv_system_efficiency', 'battery_capacity_kwh',
    'battery_banks', 'minimum_soc_percent', 'maximum_soc_percent', 'surplus_manager',
  ].filter(key => key in config).map(key => [key, config[key]]));
  const history = {};
  for (const [key, series] of Object.entries(value.history || {})) {
    if (Array.isArray(series)) history[key] = sampledSeries(series);
  }
  const forecast = value.forecast && typeof value.forecast === 'object' ? { ...value.forecast } : {};
  let forecastSeriesTruncated = false;
  for (const key of ['solar_expected', 'solar_potential']) {
    if (Array.isArray(forecast[key]?.hourly_values)) {
      forecastSeriesTruncated ||= forecast[key].hourly_values.length > 48;
      forecast[key] = { ...forecast[key], hourly_values: sampledSeries(forecast[key].hourly_values, 48) };
    }
  }
  if (Array.isArray(forecast.solar_projection_15m?.values)) {
    forecastSeriesTruncated ||= forecast.solar_projection_15m.values.length > 32;
    forecast.solar_projection_15m = { ...forecast.solar_projection_15m,
      values: sampledSeries(forecast.solar_projection_15m.values, 32) };
  }
  if (Array.isArray(forecast.weather?.daily_forecast)) {
    forecast.weather = { ...forecast.weather, daily_forecast: forecast.weather.daily_forecast.slice(0, 7) };
  }
  return {
    engine_state: value.engine_state, updated_at: value.updated_at, trust: value.trust,
    configuration, current: value.current, latest_readings: value.latest_readings,
    forecast, history, dispatch: value.dispatch, surplus_manager: value.surplus_manager,
    dispatch_execution: value.dispatch_execution, limits: value.limits,
    analysis_input_compaction: { series_limit: 48, source_data_was_downsampled:
      forecastSeriesTruncated || Object.values(value.history || {}).some(series => Array.isArray(series) && series.length > 48) },
  };
}

function compactAutomationHistory(value) {
  if (!Array.isArray(value)) return [];
  return newestFirst(value).slice(0, 100).map(item => ({
    id: item?.id, rule_id: item?.rule_id, rule_name: item?.rule_name,
    outcome: item?.outcome, reason: typeof item?.reason === 'string' ? item.reason.slice(0, 240) : '',
    occurred_at: item?.occurred_at,
    details: item?.details && typeof item.details === 'object' ? {
      action_count: Number.isInteger(item.details.action_count) ? item.details.action_count : undefined,
      error_type: typeof item.details.error_type === 'string' ? item.details.error_type.slice(0, 80) : undefined,
      actions: Array.isArray(item.details.actions) ? item.details.actions.slice(0, 12).map(action => ({
        target_type: action?.target_type, operation: action?.operation,
        command_confirmed: action?.command_confirmed, state_confirmed: action?.state_confirmed,
        error_type: typeof action?.error_type === 'string' ? action.error_type.slice(0, 80) : undefined,
      })) : undefined,
    } : {},
  }));
}

export function compactScheduledToolResult(topicId, toolName, value) {
  if (!topicId) return value;
  if (toolName === 'solarminer_topic_history' && value && typeof value === 'object') {
    const audit = Array.isArray(value.recent_audit) ? value.recent_audit : [];
    const events = Array.isArray(value.recent_device_events) ? value.recent_device_events : [];
    return {
      ...value,
      ...(value.device_engine ? { device_engine: compactScheduledToolResult(topicId, 'solarminer_device_readings', value.device_engine) } : {}),
      ...(value.energy_engine ? { energy_engine: compactEnergySummary(value.energy_engine) } : {}),
      recent_audit: newestFirst(audit).slice(0, 100),
      recent_device_events: newestFirst(events).slice(0, 100),
      automation_history: compactAutomationHistory(value.automation_history),
      ...(value.diagnostics ? { diagnostics: compactScheduledToolResult(topicId, 'solarminer_gateway_diagnostics', value.diagnostics) } : {}),
      analysis_input_compaction: {
        audit_limit: 100, event_limit: 100, automation_limit: 100,
        audit_outcomes: outcomeRollup(audit), event_outcomes: outcomeRollup(events),
        automation_outcomes: outcomeRollup(Array.isArray(value.automation_history) ? value.automation_history : []),
        audit_was_truncated: audit.length > 100, events_were_truncated: events.length > 100,
        automation_was_truncated: (value.automation_history?.length || 0) > 100,
      },
    };
  }
  if (toolName === 'solarminer_gateway_diagnostics' && value && typeof value === 'object') {
    const journal = typeof value.allowlisted_service_journal === 'string' ? value.allowlisted_service_journal : '';
    const errors = Array.isArray(value.application_errors) ? value.application_errors : [];
    return { ...value,
      application_errors: errors.slice(-20),
      allowlisted_service_journal: journal.slice(-6000),
      analysis_input_compaction: { error_limit: 20, journal_character_limit: 6000,
        errors_were_truncated: errors.length > 20, journal_was_truncated: journal.length > 6000 },
    };
  }
  if (toolName === 'solarminer_github_diagnostics' && value && typeof value === 'object') {
    const reports = Array.isArray(value.reports) ? value.reports.slice(0, 3).map(report => ({
      ...report, body: typeof report.body === 'string' ? report.body.slice(0, 1200) : '',
    })) : [];
    return { ...value, reports,
      analysis_input_compaction: { report_limit: 3, body_character_limit: 1200,
        reports_were_truncated: (value.reports?.length || 0) > reports.length },
    };
  }
  if (toolName === 'solarminer_device_readings' && value && typeof value === 'object') {
    const devices = Array.isArray(value.devices) ? value.devices : [];
    const statusWasTruncated = devices.some(device => Array.isArray(device?.status) && device.status.length > 12);
    const learningDevices = Array.isArray(value.learning?.devices) ? value.learning.devices : [];
    const compactDevices = devices.slice(0, 48).map(device => device && typeof device === 'object'
      ? { ...device, status: Array.isArray(device.status) ? device.status.slice(0, 12) : [] } : device);
    const learning = value.learning && typeof value.learning === 'object' ? value.learning : null;
    return { ...value, devices: compactDevices,
      ...(learning ? { learning: { ...learning, devices: learningDevices.slice(0, 48) } } : {}),
      analysis_input_compaction: { device_limit: 48, total_devices: devices.length,
        status_limit_per_device: 12, devices_were_truncated: devices.length > 48,
        status_was_truncated: statusWasTruncated, learning_devices_were_truncated: learningDevices.length > 48 },
    };
  }
  if (toolName === 'solarminer_recent_events' && value && typeof value === 'object') {
    const audit = Array.isArray(value.audit) ? value.audit : [];
    const events = Array.isArray(value.device_events) ? value.device_events : [];
    return { ...value,
      audit: audit.slice(0, 20),
      device_events: events.slice(0, 40),
      analysis_input_compaction: { audit_limit: 20, device_event_limit: 40,
        audit_was_truncated: audit.length > 20, device_events_were_truncated: events.length > 40 },
    };
  }
  if (toolName === 'solarminer_energy_forecast_evaluation' || toolName === 'solarminer_energy_status') {
    return compactEnergySummary(value);
  }
  return value;
}
