import assert from 'node:assert/strict';
import { test } from 'node:test';
import { compactScheduledToolResult, isToolAllowedForScheduledTopic, toolsForScheduledTopic } from './scheduled-analysis-policy.mjs';

const available = ['solarminer_device_readings', 'solarminer_recent_events', 'solarminer_energy_forecast_evaluation',
  'solarminer_gateway_diagnostics', 'solarminer_github_diagnostics', 'solarminer_update_outcomes']
  .map(name => ({ name }));

test('scheduled analyses expose only the read-only sources relevant to their topic', () => {
  assert.deepEqual(toolsForScheduledTopic('readings', available).map(item => item.name),
    ['solarminer_device_readings', 'solarminer_recent_events']);
  assert.deepEqual(toolsForScheduledTopic('solar_forecast', available).map(item => item.name),
    ['solarminer_energy_forecast_evaluation']);
  assert.deepEqual(toolsForScheduledTopic('software_quality', available).map(item => item.name),
    ['solarminer_gateway_diagnostics', 'solarminer_github_diagnostics', 'solarminer_update_outcomes']);
  assert.deepEqual(toolsForScheduledTopic('unknown', available), []);
  assert.equal(isToolAllowedForScheduledTopic('readings', 'solarminer_gateway_diagnostics'), false);
  assert.equal(isToolAllowedForScheduledTopic('', 'solarminer_gateway_diagnostics'), true);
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
