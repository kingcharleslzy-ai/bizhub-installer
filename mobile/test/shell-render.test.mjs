import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { DEMO_LEDGER_ITEMS, DEMO_METRICS, DEMO_TODOS, DEMO_WORKSPACE_META } from "../src/demo-data.js";
import {
  applyResolvedWorkspaces,
  renderSelectedWorkspaceSectionHtml,
  selectResolvedWorkspaceAt,
} from "../www/shell-app.js";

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
  assert.ok(!shellJs.includes('type="password"'), "local guide shell must delegate password entry to enterprise same-origin login page");
  assert.ok(!shellJs.includes("loginWorkspace"), "local guide shell must not invoke removed native loginWorkspace");

  for (const testId of [
    "neutral-login-screen",
    "account-input",
    "resolve-workspace-btn",
    "enter-workspace-btn",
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

test("single resolved workspace auto-selects directly while 2..8 workspaces render selectable BOS radio list and switch target workspace", () => {
  // Single resolved workspace selects directly (shell navigates straight to /app/mobile)
  const singleState = {
    accountInput: "owner@company.example",
    errorText: "",
    resolvedWorkspaces: [],
    selectedWorkspace: null,
  };

  applyResolvedWorkspaces(singleState, {
    accountId: "owner@company.example",
    workspaces: [
      {
        summary: {
          applicationOrigin: "https://alpha.enterprise.example",
          displayName: "甲企业工作台",
          connectionId: "conn-alpha",
          signerFingerprint: "fp-alpha",
        },
      },
    ],
  });

  assert.equal(singleState.selectedWorkspace.origin, "https://alpha.enterprise.example");
  assert.equal(singleState.selectedWorkspace.displayName, "甲企业工作台");
  const singleHtml = renderSelectedWorkspaceSectionHtml(singleState);
  assert.ok(singleHtml.includes('data-testid="verified-workspace-box"'));
  assert.ok(!singleHtml.includes('data-testid="workspace-choice-list"'), "Single workspace must not show multi-choice list");

  // Multi-workspace (3 enterprises)
  const multiState = {
    accountInput: "group-admin@company.example",
    errorText: "旧错误",
    resolvedWorkspaces: [],
    selectedWorkspace: null,
  };

  applyResolvedWorkspaces(multiState, {
    accountId: "group-admin@company.example",
    workspaces: [
      {
        summary: {
          applicationOrigin: "https://one.enterprise.example",
          displayName: "一号商贸公司",
          connectionId: "conn-one",
          signerFingerprint: "fp-1",
        },
      },
      {
        summary: {
          applicationOrigin: "https://two.enterprise.example",
          displayName: "二号制造公司",
          connectionId: "conn-two",
          signerFingerprint: "fp-2",
        },
      },
      {
        summary: {
          applicationOrigin: "https://three.enterprise.example",
          displayName: "三号供应链公司",
          connectionId: "conn-three",
          signerFingerprint: "fp-3",
        },
      },
    ],
  });

  assert.equal(multiState.selectedWorkspace.origin, "https://one.enterprise.example");
  const initialMultiHtml = renderSelectedWorkspaceSectionHtml(multiState);
  assert.ok(initialMultiHtml.includes('data-testid="workspace-choice-list"'));
  assert.ok(initialMultiHtml.includes("一号商贸公司"));
  assert.ok(initialMultiHtml.includes("one.enterprise.example"));
  assert.ok(initialMultiHtml.includes("二号制造公司"));
  assert.ok(initialMultiHtml.includes("two.enterprise.example"));
  assert.ok(initialMultiHtml.includes("三号供应链公司"));
  assert.ok(initialMultiHtml.includes("three.enterprise.example"));
  assert.match(initialMultiHtml, /aria-checked="true"[^>]*data-workspace-index="0"/);
  assert.match(initialMultiHtml, /aria-checked="false"[^>]*data-workspace-index="1"/);

  // User clicks workspace #2 (index 1)
  const switched = selectResolvedWorkspaceAt(multiState, 1);
  assert.equal(switched, true);
  assert.equal(multiState.selectedWorkspace.origin, "https://two.enterprise.example");
  assert.equal(multiState.selectedWorkspace.displayName, "二号制造公司");
  assert.equal(multiState.selectedWorkspace.connectionId, "conn-two");
  assert.equal(multiState.errorText, "");

  const updatedMultiHtml = renderSelectedWorkspaceSectionHtml(multiState);
  assert.match(updatedMultiHtml, /aria-checked="false"[^>]*data-workspace-index="0"/);
  assert.match(updatedMultiHtml, /aria-checked="true"[^>]*data-workspace-index="1"/);
  assert.equal(selectResolvedWorkspaceAt(multiState, 99), false);
});
