import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const pwa = readFileSync(new URL("../app.js", import.meta.url), "utf8");
const engine = readFileSync(new URL("../../../src/solarminer_gateway/app.py", import.meta.url), "utf8");
const schema = readFileSync(new URL("../../../src/solarminer_gateway/user_automation.py", import.meta.url), "utf8");

test("automation builder exposes condition logic and all four validity windows", () => {
  for (const text of ["Quando todas as condições forem cumpridas", "Quando qualquer condição for cumprida",
    "Dia todo", "Durante o dia", "Durante a noite", "Personalizado", "Condições meteorológicas",
    "Estado do dispositivo", "condition-add-schedule", "schedule-weekdays-confirm"]) assert.ok(pwa.includes(text), `missing ${text}`);
});

test("automation actions can be added in order, including delay and other-rule activation", () => {
  for (const text of ["action-delay-confirm", "automation-target:", "automation-state:",
    "Enviar notificação", "Alterar modo de ativação"]) assert.ok(pwa.includes(text), `missing ${text}`);
  assert.match(schema, /MAX_ACTIONS\s*=\s*256/);
  assert.match(schema, /automation_rule_action_not_found|automation_rule_action_invalid/);
  assert.match(engine, /_execute_user_automation_sequence/);
  assert.match(engine, /evaluation_interval_seconds": 1/);
});

test("automation editor can build a persisted if/then/else block from a known local condition", () => {
  for (const text of ["Executar ações conforme uma condição", "if-condition-confirm", "if-branch:then",
    "if-branch:else", "if-save", "automationActionPayload", "userAutomationIfDraft"])
    assert.ok(pwa.includes(text), `missing ${text}`);
  assert.match(schema, /MAX_ACTION_DEPTH\s*=\s*4/);
  assert.match(schema, /def resolve_action_plan\(/);
  assert.match(engine, /pending_action_branches/);
  assert.match(engine, /conditional_branches/);
});

test("manual actions are saved and dispatched through the Gateway runner", () => {
  for (const text of ["type:\"manual\"", "data-user-auto=\"run\"", "runGatewayUserAutomation", "automation_manual_trigger_exclusive", "/run"]) {
    assert.ok(`${pwa} ${engine} ${schema}`.includes(text), `missing ${text}`);
  }
  assert.match(engine, /automation_run_in_progress/);
  assert.match(engine, /automation_disabled/);
});

test("automation trigger editor preserves provider type for Shelly local states", () => {
  assert.match(pwa, /source\.trigger_type\|\|"tuya_state"/);
  assert.match(pwa, /item\.trigger_type\|\|"tuya_state"/);
  assert.match(schema, /shelly_state/);
  assert.match(engine, /shelly_state/);
});

test("unsupported starters are visibly disabled instead of appearing executable", () => {
  for (const text of ["o Gateway não recebe eventos de localização", "não existe integração de alarme", "não existe fonte local de alertas de emergência", "row.disabled?`<span class=\"source-tag\">Indisponível</span>", "Não envia notificações push para o telemóvel."]) {
    assert.ok(pwa.includes(text), `missing ${text}`);
  }
});

test("schedule rule persistence carries recurrence and combines scope with trigger mode", () => {
  assert.match(pwa, /trigger_mode:userAutomationConditionMode,validity,error_policy:.*actions,enabled:userAutomationEditingId\?/);
  assert.match(pwa, /\?\?true\):true/);
  assert.match(pwa, /repeat:draft\.repeat\|\|"daily"/);
  assert.match(schema, /automation_schedule_repeat_invalid/);
  assert.match(schema, /weather_state/);
  assert.match(engine, /scope_ended/);
  assert.match(engine, /_user_automation_reversal/);
});

test("wait, repeat, parallel, notification and failure policy are wired through editor and runtime", () => {
  for (const text of ["action-wait", "wait-save", "action-repeat", "action-parallel", "flow-save",
    "action-notification", "notification-save", "userAutomationActionConfigDraft", "data-automation-error-policy"])
    assert.ok(pwa.includes(text), `missing ${text}`);
  assert.match(schema, /automation_wait_invalid/);
  assert.match(schema, /automation_repeat_invalid/);
  assert.match(schema, /automation_parallel_requires_idempotent_actions/);
  assert.match(schema, /automation_notification_invalid/);
  assert.match(engine, /wait_action_index/);
  assert.match(engine, /notification_created/);
  assert.match(engine, /ThreadPoolExecutor\(max_workers=min\(4, len\(action\["actions"\]\)\)/);
});

test("automation list explains multiple starters and exposes the latest decision trace", () => {
  assert.match(pwa, /triggers\.map\(describeTrigger\)/);
  assert.match(pwa, /rule\.last_evaluation\?\.triggers/);
  assert.match(pwa, /rule\.last_evaluation\?\.conditions/);
  assert.match(pwa, /step\.command_confirmed===false/);
  assert.match(schema, /last_evaluation/);
});
