import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const app = readFileSync(resolve(root, "app.js"), "utf8");
const styles = readFileSync(resolve(root, "styles.css"), "utf8");

test("sunrise and sunset schedule uses before/after and scrollable hour/minute selectors", () => {
  assert.match(app, /data-automation-menu="schedule-direction:before"/);
  assert.match(app, /data-automation-menu="schedule-direction:after"/);
  assert.match(app, /data-automation-offset-hours/);
  assert.match(app, /data-automation-offset-minutes/);
  assert.match(app, /Array\.from\(\{length:24\}/);
  assert.match(app, /Array\.from\(\{length:60\}/);
  assert.match(app, /Deslocamento em relação ao \$\{eventLabel\}\. Usa o horário solar diário configurado no Gateway\./);
  assert.match(app, /offsetDirection==="after"\?magnitude:-magnitude/);
  assert.match(app, /depois do/);
  assert.match(app, /antes do/);
  assert.doesNotMatch(app, /schedule-offset:/);
  assert.doesNotMatch(app, /schedule-city|data-automation-schedule-city|title:"Cidade"/);
  assert.match(styles, /automation-offset-direction/);
  assert.match(styles, /automation-offset-selectors/);
});
