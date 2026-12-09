import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { DEMO_LEDGER_ITEMS, DEMO_METRICS, DEMO_TODOS, DEMO_WORKSPACE_META } from "../src/demo-data.js";

const TEST_DIR = path.dirname(fileURLToPath(import.meta.url));
const MOBILE_ROOT = path.resolve(TEST_DIR, "..");
const WWW_DIR = path.join(MOBILE_ROOT, "www");

test("built neutral mobile shell exposes 390x844 mobile viewport, discovery, QR/manual URL, and 4-tab demo", async () => {
  const indexHtml = await readFile(path.join(WWW_DIR, "index.html"), "utf8");
  const stylesCss = await readFile(path.join(WWW_DIR, "styles.css"), "utf8");
  const shellJs = await readFile(path.join(WWW_DIR, "shell-app.js"), "utf8");

  assert.ok(indexHtml.includes("viewport-fit=cover"));
  assert.ok(indexHtml.includes("<title>BizHub BOS</title>"));

  // Neutral discovery, collapsible QR/manual URL fallback, and passwordless demo entrypoints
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
  ]) {
    assert.ok(shellJs.includes(`data-testid="${testId}"`), `Missing testid: ${testId}`);
  }

  // Responsive 390x844 layout constraints: zero horizontal overflow and 4-column bottom tab bar
  assert.ok(stylesCss.includes("overflow-x: hidden"));
  assert.ok(stylesCss.includes("grid-template-columns: repeat(4, minmax(0, 1fr))"));

  // Commercial demo ledger completeness
  assert.equal(DEMO_WORKSPACE_META.tabCount, 4);
  assert.ok(DEMO_TODOS.length >= 3);
  assert.ok(DEMO_LEDGER_ITEMS.length >= 4);
  assert.equal(DEMO_METRICS.length, 4);
});
