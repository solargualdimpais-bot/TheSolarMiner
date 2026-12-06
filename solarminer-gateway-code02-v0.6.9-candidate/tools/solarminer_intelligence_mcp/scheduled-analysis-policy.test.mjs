import assert from 'node:assert/strict';
import { test } from 'node:test';
import { analysisToolRestrictions, boundScheduledToolResult, compactScheduledToolResult, isToolAllowedForScheduledTopic, toolsForScheduledTopic } from './scheduled-analysis-policy.mjs';

const available = ['solarminer_device_readings', 'solarminer_recent_events', 'solarminer_energy_forecast_evaluation',
  'solarminer_gateway_diagnostics', 'solarminer_github_diagnostics', 'solarminer_update_outcomes',
  'solarminer_topic_history', 'solarminer_source_code']
  .map(name => ({ name }));

test('scheduled analyses expose only the read-only sources relevant to their topic', () => {
  assert.deepEqual(toolsForScheduledTopic('readings', available).map(item => item.name),
    ['solarminer_topic_history', 'solarminer_source_code']);
  assert.deepEqual(toolsForScheduledTopic('solar_forecast', available).map(item => item.name),
    ['solarminer_topic_history', 'solarminer_source_code']);
  assert.deepEqual(toolsForScheduledTopic('software_quality', available).map(item => item.name),
    ['solarminer_topic_history', 'solarminer_source_code']);
  assert.deepEqual(toolsForScheduledTopic('unknown', available), []);
  assert.equal(isToolAllowedForScheduledTopic('readings', 'solarminer_gateway_diagnostics'), false);
  assert.equal(isToolAllowedForScheduledTopic('', 'solarminer_gateway_diagnostics'), true);
});

test('scheduled analysis hides native tools but keeps topic MCP tools available', () => {
  const scheduled = analysisToolRestrictions({ scheduledTopicId: 'gateway_communication' }).disallowedTools;
  assert.ok(scheduled.includes('Bash'));
  assert.ok(scheduled.includes('Read'));
  assert.ok(scheduled.includes('Glob'));
  assert.ok(scheduled.includes('Write'));
  assert.equal(scheduled.includes('mcp__solarminer__*'), false);
  assert.deepEqual(analysisToolRestrictions({}), {});
  const repair = analysisToolRestrictions({ scheduledTopicId: 'gateway_communication', repairMode: true }).disallowedTools;
  assert.ok(repair.includes('mcp__solarminer__*'), 'format-only retry must not see MCP or native tools');
});

test('scheduled diagnostics and repository reports are bounded and mark omissions', () => {
  const diagnostics = compactScheduledToolResult('software_quality', 'solarminer_gateway_diagnostics', {
    application_errors: Array.from({ length: 30 }, (_, index) => ({ index })),
    allowlisted_service_journal: 'x'.repeat(24000),
  });
  assert.equal(diagnostics.application_errors.length, 20);
  assert.equal(diagnostics.allowlisted_service_journal.length, 6000);
  assert.equal(diagnostics.analysis_input_compaction.journal_was_truncated, true);

  const github = compactScheduledToolResult('software_quality', 'solarminer_github_diagnostics', {
    reports: Array.from({ length: 8 }, (_, index) => ({ number: index + 1, body: 'y'.repeat(6000) })),
  });
  assert.equal(github.reports.length, 3);
  assert.equal(github.reports[0].body.length, 1200);
  assert.equal(github.analysis_input_compaction.reports_were_truncated, true);
});

test('scheduled energy data preserves all scalar metrics and samples long series across their full period', () => {
  const value = {
    engine_state: 'READ_ONLY_ANALYTICS', current: { pv_power_w: 800 },
    configuration: { pv_capacity_kw: 5, secret_not_for_analysis: 'excluded' },
    history: { pv_total_power: Array.from({ length: 12000 }, (_, index) => ({ value: index, observed_at: index })) },
    forecast: { solar_expected: { hourly_values: Array.from({ length: 72 }, (_, index) => index) } },
  };
  const compact = compactScheduledToolResult('solar_forecast', 'solarminer_energy_forecast_evaluation', value);
  assert.equal(compact.current.pv_power_w, 800);
  assert.equal(compact.configuration.pv_capacity_kw, 5);
  assert.equal('secret_not_for_analysis' in compact.configuration, false);
  assert.equal(compact.history.pv_total_power.length, 48);
  assert.equal(compact.history.pv_total_power[0].value, 0);
  assert.equal(compact.history.pv_total_power.at(-1).value, 11999);
  assert.equal(compact.analysis_input_compaction.source_data_was_downsampled, true);
  assert.equal(compact.forecast.solar_expected.hourly_values.length, 48);
});

test('interactive analysis inputs are unchanged', () => {
  const value = { allowlisted_service_journal: 'x'.repeat(24000) };
  assert.equal(compactScheduledToolResult('', 'solarminer_gateway_diagnostics', value), value);
  assert.equal(toolsForScheduledTopic('', available), available);
});

test('topic history compacts every included source and marks omitted records', () => {
  const compact = compactScheduledToolResult('gateway_communication', 'solarminer_topic_history', {
    recent_audit: Array.from({ length: 130 }, (_, index) => ({ index })),
    recent_device_events: Array.from({ length: 140 }, (_, index) => ({ index })),
    automation_history: Array.from({ length: 110 }, (_, index) => ({ id: index, details: { secret: 'must not escape' } })),
    device_engine: { devices: Array.from({ length: 60 }, (_, index) => ({ id: index })) },
    diagnostics: { application_errors: Array.from({ length: 25 }, (_, index) => ({ index })),
      allowlisted_service_journal: 'x'.repeat(7000) },
  });
  assert.equal(compact.recent_audit.length, 100);
  assert.equal(compact.recent_device_events.length, 100);
  assert.equal(compact.automation_history.length, 100);
  assert.equal(compact.device_engine.devices.length, 48);
  assert.equal(compact.diagnostics.application_errors.length, 20);
  assert.equal(compact.analysis_input_compaction.audit_was_truncated, true);
  assert.equal(compact.analysis_input_compaction.automation_was_truncated, true);
  assert.equal(JSON.stringify(compact).includes('must not escape'), false);
});

test('scheduled MCP results stay within a total character budget and report what was omitted', () => {
  const input = { topic_id: 'gateway_communication', gateway_version: '0.6.303',
    recent_device_events: Array.from({ length: 200 }, (_, index) => ({ id: index, detail: 'event'.repeat(80) })),
    diagnostics: { allowlisted_service_journal: 'journal-entry\n'.repeat(5000) },
    history_window: { hours: 168, since: '2026-01-01T00:00:00Z' } };
  const bounded = boundScheduledToolResult(input, 5000);
  assert.ok(JSON.stringify(bounded).length <= 5000);
  assert.equal(bounded.topic_id, input.topic_id);
  assert.equal(bounded.gateway_version, input.gateway_version);
  assert.equal(bounded.analysis_input_compaction.output_was_truncated, true);
  assert.ok(bounded.analysis_input_compaction.truncated_paths.length > 0);
  assert.ok(input.recent_device_events.length === 200, 'bounding must not mutate the original tool result');
});
