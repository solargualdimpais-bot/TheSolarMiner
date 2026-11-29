import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const read = (base, file) => readFileSync(resolve(base, file), "utf8");

test("Owner PWA uses Gateway readings and keeps equipment associations available", () => {
  const auth = read(root, "gateway-auth.js");
  const app = read(root, "app.js");
  assert.match(auth, /readGatewayEnergy\(historyHours = 24, historyUntil = null, \{ signal \} = \{\}\)/);
  assert.match(auth, /history_hours: String\(historyHours\)/);
  assert.match(auth, /params\.set\("history_until", historyUntil\)/);
  assert.match(auth, /\/api\/v1\/energy\/engine\/config/);
  assert.match(app, /SOC da bateria/);
  assert.match(app, /reportedSocOnly\?`Lido diretamente do Deye/);
  assert.match(app, /leitura direta e recente do SOC do Deye/);
  assert.match(app, /Energia acima do SOC mínimo/);
  assert.match(app, /Autonomia até ao corte · sem solar/);
  assert.match(app, /perfil \$\{esc\(autonomy\.history_days_used\?\?0\)\} dias \+ consumo atual/);
  assert.match(app, /battery-flow-kpi \$\{batteryFlowClass\}/);
  assert.match(app, /batteryFlowClass==="charge"\?"A carregar":batteryFlowClass==="discharge"\?"A descarregar"/);
  assert.match(read(root, "styles.css"), /battery-flow-kpi\.charge strong\{color:var\(--blue\)\}/);
  assert.match(read(root, "styles.css"), /battery-flow-kpi\.discharge strong\{color:var\(--red\)\}/);
  assert.match(app, /battery_autonomy_forecast/);
  assert.match(app, /<h2>Até ao fim do dia<\/h2>/);
  assert.match(app, /<small>Solar restante<\/small>/);
  assert.match(app, /<small>Potencial restante<\/small>/);
  assert.match(app, /<small>Saldo após consumo<\/small>/);
  assert.match(app, /solar_horizon_daily/);
  assert.match(app, /Produção solar · próximas 24 h/);
  assert.match(app, /Produção solar · próximas 48 h \(acumulado\)/);
  assert.match(app, /LOCATION_NOT_CONFIGURED/);
  assert.match(app, /PV_CAPACITY_NOT_CONFIGURED/);
  assert.match(app, /WEATHER_UNAVAILABLE/);
  assert.match(app, /FORECAST_DATA_UNAVAILABLE/);
  assert.match(app, /Estimativa parcial e conservadora/);
  assert.match(app, /cobertura: 24 h/);
  assert.match(app, /Recuperada após o pôr do sol/);
  assert.match(app, /capture_reason==="missing_snapshot_recovery"/);
  assert.match(app, /será renovada no pôr do sol/);
  assert.match(app, /próxima atualização no próximo pôr do sol/);
  assert.match(app, /Previsão do dia comparada com a produção medida/);
  assert.match(app, /data-engine-history-day="-1"/);
  assert.match(app, /class="engine-history-arrow left" data-engine-history-day="-1"/);
  assert.match(app, /class="engine-history-arrow right" data-engine-history-day="1"/);
  assert.match(app, /dayKey>=todayKey\|\|loading\?/);
  assert.match(read(root, "styles.css"), /\.engine-history-arrow\.left\{left:0\}/);
  assert.match(app, /FV medido acumulado/);
  assert.match(app, /bank\.active!==false/);
  assert.match(app, /Potência FV estimada \+1 h/);
  assert.match(app, /Consumo estimado \+1 h/);
  assert.match(app, /SOC futuro/);
  assert.match(app, /LIVE_UNVERIFIED/);
  assert.match(app, /Disjuntor de alimentação e medição/);
  assert.match(app, /data-miner-breaker-save/);
  assert.match(app, /renderSurplusManager\(\)/);
  assert.match(app, /Consumo estimado/);
  assert.match(auth, /controlGatewayTuyaSwitch/);
  assert.match(auth, /\/api\/v1\/integrations\/tuya\/switch/);
});

test("Energy Engine is focused on measurement, readings and history", () => {
  const app = read(root, "app.js");
  for (const tab of ["summary", "readings", "history"]) {
    assert.match(app, new RegExp(`data-engine-tab="${tab}"`));
    assert.match(app, new RegExp(`data-engine-tab-panel="${tab}"`));
  }
  assert.doesNotMatch(app, /data-engine-tab="(?:loads|system)"/);
  assert.match(app, /const engineTab=e\.target\.closest\("\[data-engine-tab\]"\)/);
  assert.match(app, /enginePanels\.forEach\(panel=>\{panel\.hidden=panel\.dataset\.engineTabPanel!==energyEngineActiveTab;\}\)/);
  assert.match(app, /function renderSurplusManager\(\)/);
});

test("Gateway package embeds the maintained PWA source", () => {
  const build = read(resolve(root, "../.."), "packaging/build-deb.sh");
  assert.ok(build.includes('cp -R "$ROOT/web/pwa/." "$STAGE/usr/share/solarminer/pwa/'));
});
