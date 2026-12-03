// Keep scheduled analysis inputs relevant to one theme and within the configured
// Ollama context. Interactive Intelligence requests retain the full read-only toolset.
const TOPIC_TOOLS = Object.freeze({
  readings: ['solarminer_device_readings', 'solarminer_recent_events'],
  solar_forecast: ['solarminer_energy_forecast_evaluation'],
  gateway_communication: ['solarminer_device_readings', 'solarminer_gateway_diagnostics'],
  automations: ['solarminer_device_response_history', 'solarminer_gateway_diagnostics'],
  software_quality: ['solarminer_gateway_diagnostics', 'solarminer_github_diagnostics', 'solarminer_update_outcomes'],
  surplus_management: ['solarminer_energy_forecast_evaluation'],
});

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
  const sampled = [];
  for (let index = 0; index < limit; index += 1) {
    sampled.push(values[Math.round(index * (values.length - 1) / (limit - 1))]);
  }
  return sampled;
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

export function compactScheduledToolResult(topicId, toolName, value) {
  if (!topicId) return value;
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
