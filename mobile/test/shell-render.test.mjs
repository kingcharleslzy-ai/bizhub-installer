import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { DEMO_LEDGER_ITEMS, DEMO_METRICS, DEMO_TODOS, DEMO_WORKSPACE_META } from "../src/demo-data.js";

const TEST_DIR = path.dirname(fileURLToPath(import.meta.url));
const MOBILE_ROOT = path.resolve(TEST_DIR, "..");
const WWW_DIR = path.join(MOBILE_ROOT, "www");

test("built neutral mobile shell stays pure lightweight guide + 4-tab demo without cross-origin www/app bundle", async () => {
  assert.equal(existsSync(path.join(WWW_DIR, "app")), false);
  assert.equal(existsSync(path.join(WWW_DIR, "bridge-autoload.js")), false);
  assert.equal(existsSync(path.join(WWW_DIR, "workspace-session.js")), true);
  assert.equal(existsSync(path.join(WWW_DIR, "hold-to-talk.js")), true);

  const indexHtml = await readFile(path.join(WWW_DIR, "index.html"), "utf8");
  const stylesCss = await readFile(path.join(WWW_DIR, "styles.css"), "utf8");
  const shellJs = await readFile(path.join(WWW_DIR, "shell-app.js"), "utf8");

  assert.ok(indexHtml.includes("viewport-fit=cover"));
  assert.ok(indexHtml.includes("<title>BizHub BOS</title>"));
  assert.ok(!shellJs.includes("warmup("), "shell-app.js must not invoke mount-time voice warmup");

  for (const testId of [
    "neutral-login-screen",
    "account-input",
    "resolve-workspace-btn",
    "manual-url-details",
    "scan-qr-btn",
    "manual-url-input",
    "enter-demo-btn",
    "demo-workspace-screen",
    "demo-tab-bar",
    "voice-hold-btn",
    "offline-fallback-screen",
    "retry-workspace-btn",
  ]) {
    assert.ok(shellJs.includes(`data-testid="${testId}"`), `Missing testid: ${testId}`);
  }

  assert.ok(stylesCss.includes("overflow-x: hidden"));
  assert.ok(stylesCss.includes("grid-template-columns: repeat(4, minmax(0, 1fr))"));

  assert.equal(DEMO_WORKSPACE_META.tabCount, 4);
  assert.ok(DEMO_TODOS.length >= 3);
  assert.ok(DEMO_LEDGER_ITEMS.length >= 4);
  assert.equal(DEMO_METRICS.length, 4);
});
