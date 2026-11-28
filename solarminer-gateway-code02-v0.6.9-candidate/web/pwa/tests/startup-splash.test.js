import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';

const app = fs.readFileSync(new URL('../app.js', import.meta.url), 'utf8');
const html = fs.readFileSync(new URL('../index.html', import.meta.url), 'utf8');
const css = fs.readFileSync(new URL('../styles.css', import.meta.url), 'utf8');
const worker = fs.readFileSync(new URL('../service-worker.js', import.meta.url), 'utf8');

test('startup splash welcomes the signed-in user and reports the actual Gateway probe outcome', () => {
  assert.match(html, /id="startup-splash"[^>]*aria-live="polite"/);
  assert.match(html, /id="startup-welcome"/);
  assert.match(html, /<img class="startup-emblem-sun" src="assets\/startup-sun-plasma\.png"/);
  assert.match(html, /class="startup-emblem-logo"/);
  assert.match(html, /startup-emblem-core/);
  assert.match(worker, /assets\/startup-sun-plasma\.png/);
  assert.match(css, /startup-emblem-sun\{[^}]*drop-shadow\(0 0 54px rgba\(255,181,20,.35\)\)/);
  assert.match(css, /startup-emblem-logo\{filter:drop-shadow/);
  assert.match(css, /startup-sun::before\{[^}]*radial-gradient\(circle/);
  assert.match(css, /\.startup-emblem-core\{[^}]*border-radius:50%/);
  assert.match(html, /id="startup-step"/);
  assert.match(app, /startupGatewayCandidates\(endpoint,!sessionInfo\(\)\.authenticated\)/);
  assert.match(app, /browser_network_error/);
  assert.match(app, /Falha de transporte do browser \(rede, DNS, TLS ou CORS\)/);
  assert.match(app, /Um endereço alternativo guardado respondeu/);
  assert.match(app, /Bem-vindo, \$\{username\}/);
  assert.match(app, /A testar comunicação com o Gateway/);
  assert.match(app, /await gatewayManager\.check\(candidate\)/);
  assert.match(app, /await refreshGatewayReadings\(\{startup:true\}\)/);
  assert.match(app, /startupTimer=startup\?window\.setTimeout\(\(\)=>startupController\.abort\(\),12000\):0/);
  assert.match(app, /A consultar meteorologia, energia e leituras atuais no Gateway/);
  assert.match(app, /Gateway respondeu; sem leituras válidas/);
  assert.match(app, /Última leitura \$\{currentTimeLabel\(state\.lastMeasurementAt\)\}/);
  assert.match(app, /if \(!measured\.length\) return "UNKNOWN"/);
  assert.match(app, /state\.dataStatus = state\.lastUpdated \? "STALE" : "UNAVAILABLE"/);
  assert.match(app, /STARTUP_SPLASH_MIN_VISIBLE_MS=3000/);
  assert.match(app, /STARTUP_SPLASH_MIN_VISIBLE_MS-\(performance\.now\(\)-startupSplashStartedAt\)/);
  assert.match(app, /Gateway encontrado/);
  assert.match(app, /Gateway indisponível neste momento/);
  assert.match(app, /void runStartupSequence\(\)/);
});

test('startup splash leaves with a sunset-style fade and respects reduced motion', () => {
  assert.match(app, /splash\.classList\.add\("is-leaving"\)/);
  assert.match(app, /splash\.hidden=true/);
  assert.match(css, /\.startup-splash\.is-leaving\{opacity:0/);
  assert.match(css, /startup-emblem-flip 3s linear infinite/);
  assert.match(css, /@keyframes startup-emblem-flip\{from\{transform:rotateY\(0\)\}to\{transform:rotateY\(360deg\)\}\}/);
  assert.match(css, /rotateY\(180deg\)/);
  assert.match(css, /prefers-reduced-motion:reduce\)\{\.startup-splash/);
});
