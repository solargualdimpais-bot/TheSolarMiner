import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";

const root = new URL("../../solarminer-gateway-code02-v0.6.9-candidate/", import.meta.url);
const pwaPackage = JSON.parse(fs.readFileSync(new URL("web/pwa/package.json", root), "utf8"));
const app = fs.readFileSync(new URL("web/pwa/app.js", root), "utf8");
const api = fs.readFileSync(new URL("web/pwa/gateway-auth.js", root), "utf8");
const worker = fs.readFileSync(new URL("web/pwa/service-worker.js", root), "utf8");
const backend = fs.readFileSync(new URL("src/solarminer_gateway/app.py", root), "utf8");
const engine = fs.readFileSync(new URL("src/solarminer_gateway/user_automation.py", root), "utf8");

test("live Automatismos is a persistent Gateway feature, separate from the surplus manager", () => {
  assert.match(app, /function renderUserAutomationPage\(\)/);
  assert.match(app, /Este motor é independente da Gestão de excedentes/);
  assert.match(app, /createGatewayUserAutomation\(payload\)/);
  assert.match(app, /updateGatewayUserAutomation\(userAutomationEditingId,payload\)/);
  assert.match(backend, /@app\.get\("\/api\/v1\/automations"\)/);
  assert.match(backend, /@app\.post\("\/api\/v1\/automations"\)/);
  assert.match(engine, /CREATE TABLE IF NOT EXISTS user_automation_rules/);
});

test("automation API supports edits, deletion, dry-run, and owner authorization", () => {
  for (const operation of ["readGatewayUserAutomations", "createGatewayUserAutomation", "updateGatewayUserAutomation", "deleteGatewayUserAutomation", "dryRunGatewayUserAutomation"]) {
    assert.ok(api.includes(`function ${operation}`) || api.includes(` ${operation}(`), `${operation} wrapper is present`);
  }
  assert.match(backend, /@app\.post\("\/api\/v1\/automations\/dry-run"\)/);
  assert.match(backend, /require_permission\("manage_gateway"\)/);
  assert.match(backend, /_require_owner\(session, conn\)/);
});

test("local engine rejects stale Tuya inputs and dispatches explicit, bounded actions", () => {
  assert.match(engine, /item\.get\("connection_state"\) != "local_responded"/);
  assert.match(engine, /item\.get\("device_engine_managed"\) is not True/);
  assert.match(engine, /item\.get\("measurement_valid"\) is not True/);
  assert.match(engine, /five-latency deadline/);
  assert.match(backend, /"measurement_validity_policy": "five_times_device_latency"/);
  assert.match(engine, /MAX_RULES = 100/);
  assert.match(engine, /not 1 <= len\(actions\) <= MAX_ACTIONS/);
  assert.match(backend, /_user_automation_loop\(\)/);
  assert.match(backend, /asyncio\.sleep\(1\)/);
  assert.match(backend, /pending_action_payload/);
  assert.match(backend, /retry_after/);
  assert.match(backend, /control_tuya_switch\(config, action\["device_id"\], on, code=action\["code"\]\)/);
  assert.match(backend, /control_switch\(host, int\(device\.get\("generation"\) or 0\)/);
});

test("Owner menu exposes rule simulation, ordered actions, and execution history", () => {
  assert.match(app, /Simular condição/);
  assert.match(app, /Então executar estas ações, por ordem/);
  assert.match(app, /Execuções recentes/);
  assert.match(app, /Nenhum comando foi enviado/);
});

test("automation builder exposes supported manual and Tuya status triggers", () => {
  assert.match(app, /data-automation-menu="create"/);
  assert.match(app, /TOCAR PARA EXECUTAR/);
  assert.match(app, /QUANDO O STATUS DO DISPOSITIVO MUDA/);
  assert.match(app, /status-functions:/);
  assert.match(app, /status-value:/);
  assert.match(app, /A Cloud declarou um valor booleano, mas não forneceu um range explícito/);
  assert.match(app, /type:"manual"/);
  assert.match(app, /data-user-auto="run"/);
  assert.match(app, /runGatewayUserAutomation/);
  assert.match(app, /location.*Indisponível/s);
});

test("Tuya status selector uses Portuguese capability names and hides technical schema metadata", () => {
  const statusMenu = app.slice(app.indexOf('if(view.startsWith("status-functions:"))'), app.indexOf('if(view.startsWith("status-value:"))'));
  assert.match(statusMenu, /tuyaFriendlyCapabilityLabel\(/);
  assert.match(statusMenu, /return \{title:label,action:/);
  assert.doesNotMatch(statusMenu, /subtitle:/);
  assert.match(app, /online_state:"Estado online"/);
  assert.match(app, /light_mode:"Modo da luz"/);
  assert.match(app, /declaredRange\.map\(value=>\(\{title:tuyaEnumValuePt\(value\),action:`status-enum:/);
  const header = app.slice(app.indexOf("function automationMenuHeader("), app.indexOf("function automationMenuRows("));
  assert.match(header, /aria-label="Voltar"/);
  assert.doesNotMatch(header, />‹ Voltar</);
  const css = fs.readFileSync(new URL("../../solarminer-gateway-code02-v0.6.9-candidate/web/pwa/styles.css", import.meta.url), "utf8");
  assert.match(css, /automation-prototype-header h2\{width:100%[^}]*text-align:center/);
});

test("Tuya automation condition preview supports operators, range input, multiple conditions, and all/any logic", () => {
  const valueMenu = app.slice(app.indexOf('if(view.startsWith("status-value:"))'), app.indexOf('if(view==="status-conditions")'));
  assert.match(valueMenu, /\[\["lt","Menor que"\],\["eq","Igual"\],\["gt","Maior que"\]\]/);
  assert.match(valueMenu, /data-automation-operator=/);
  assert.match(valueMenu, /data-automation-range/);
  assert.match(valueMenu, /automationMenuHeader\(title,`status-functions:\$\{deviceId\}`,"status-next"\)/);
  assert.match(app, /userAutomationPreviewConditions\.push\(/);
  assert.match(app, /data-automation-menu="status-add"/);
  assert.match(app, /Quando todas as condições forem cumpridas/);
  assert.match(app, /Quando qualquer condição for cumprida/);
  assert.match(app, /data-automation-mode="all"/);
  assert.match(app, /data-automation-mode="any"/);
  assert.match(app, /data-automation-remove-condition=/);
  assert.match(app, /"status-next"/);
  assert.match(app, /data-preview-range-value/);
  assert.match(app, /automation-condition-section/);
  assert.match(app, /function automationPreviewNotice\(\)\{return "";\}/);
});

test("automation Then section saves configured actions and returns to the correct builder", () => {
  assert.match(app, /data-automation-menu="tap-actions" aria-label="Adicionar tarefa"/);
  assert.match(app, /automation-tap-task/);
  for (const title of ["Controlar um dispositivo", "Selecionar \/ ativar automatismos", "Atrasar a ação", "Enviar notificação", "Alterar modo de ativação"]) assert.ok(app.includes(title), `Then action ${title} is available`);
  assert.match(app, /action-select:/);
  assert.match(app, /function appendAutomationAction\(action\)/);
  assert.match(app, /userAutomationPreviewActions\[userAutomationPreviewActions\.length\]=action/);
  assert.match(app, /data-automation-remove-action=/);
  assert.match(app, /userAutomationActionReturnView=userAutomationIfDraft\?"action-if":userAutomationPreviewTrigger\?\.type==="manual"\?"tap":"status-conditions"/);
  assert.match(app, /createGatewayUserAutomation\(payload\)/);
  assert.match(app, /updateGatewayUserAutomation\(userAutomationEditingId,payload\)/);
});

test("automation device flow lists unique devices, then product-specific functions and typed controls", () => {
  assert.match(app, /const targets=state\.userAutomations\?\.capabilities\?\.targets\|\|\[\],meta=favoriteMeta\(\),byId=new Map\(\)/);
  assert.match(app, /for\(const target of targets\)/);
  assert.match(app, /automation-filter-pills/);
  assert.match(app, /action-room:/);
  assert.match(app, /action-type:/);
  assert.match(app, /action-device-targets/);
  assert.match(app, /action-target:/);
  assert.match(app, /Reverter estado/);
  assert.match(app, /data-action-brightness/);
  assert.match(app, /operation:"setting"/);
  assert.match(app, /operation:item\.operation==="toggle"\?"toggle":"switch"/);
  assert.match(app, /operation:"brightness",device_id:item\.device_id,component:item\.component,channel:item\.channel,percent:item\.percent/);
  assert.match(app, /operation:"setting",device_id:item\.device_id,code:item\.code,value:item\.value/);
  assert.match(app, /automation-icon-add/);
  assert.match(backend, /"operations": \["switch", "toggle"\]/);
});

test("status-device selector filters favorites, configured divisions, then all devices without manufacturer tabs", () => {
  assert.match(app, /automation-filter-pills" aria-label="Filtrar dispositivos"/);
  assert.match(app, /allButton\("favorites","Favoritos"\)/);
  assert.match(app, /favoriteIds\.has\(device\.device_id\)/);
  assert.match(app, /divisionFor\(device\)/);
  assert.match(app, /allButton\("all","Todos os dispositivos"\)/);
  assert.match(app, /status-filter:/);
  assert.doesNotMatch(app, /<span>Tuya<\/span>/);
});

test("static cache is versioned for the current Owner admin release", () => {
  const expectedCache = `the-solar-miner-static-v${pwaPackage.version}-automation-execution-traces`;
  assert.ok(worker.includes(expectedCache), `service worker cache must match embedded PWA ${pwaPackage.version}`);
});

test("Agenda trigger opens navigable time, sunrise, sunset, and repeat controls without a city selector", () => {
  assert.match(app, /id:"schedule",title:"AGENDA",icon:"◷",ready:true/);
  assert.match(app, /if\(view==="schedule-type"\)/);
  assert.match(app, /schedule-select:fixed/);
  assert.match(app, /schedule-select:sunrise/);
  assert.match(app, /schedule-select:sunset/);
  assert.match(app, /if\(view==="schedule-config"\)/);
  assert.match(app, /schedule-repeat/);
  assert.match(app, /data-automation-offset-hours/);
  assert.match(app, /schedule-repeat-select:/);
  assert.match(app, /userAutomationMenuView=trigger==="status"\?"status-device":trigger==="schedule"\?"schedule-type":trigger==="weather"\?"condition-add":"tap"/);
  assert.match(app, /userAutomationPreviewTrigger&&userAutomationPreviewActions\.length/);
});
