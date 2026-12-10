import assert from "node:assert/strict";
import { createRequire } from "node:module";
import test from "node:test";

const require = createRequire(import.meta.url);
const {
  ownSiteExternalUrl,
  remoteRequestAllowed,
} = require("../electron/network-policy.cjs");

test("new-window links open in the system browser only for the workspace's own sites and official download links", () => {
  const own = ["https://tenant.example.com"];
  assert.equal(ownSiteExternalUrl("https://tenant.example.com/app/growth", own), "https://tenant.example.com/app/growth");
  assert.equal(ownSiteExternalUrl("https://bos.tenant.example.com/app/sales-invoice/X", own), "https://bos.tenant.example.com/app/sales-invoice/X");
  assert.equal(ownSiteExternalUrl("https://qilinshuzhi.com/download", own), "https://qilinshuzhi.com/download");
  assert.equal(ownSiteExternalUrl("https://www.qilinshuzhi.com/download", own), "https://www.qilinshuzhi.com/download");
  assert.equal(ownSiteExternalUrl("https://testflight.apple.com/join/example", own), "https://testflight.apple.com/join/example");
  assert.equal(ownSiteExternalUrl("http://qilinshuzhi.com/download", own), null);
  assert.equal(ownSiteExternalUrl("https://qilinshuzhi.com:8443/download", own), null);
  assert.equal(ownSiteExternalUrl("https://qilinshuzhi.com.evil.example/download", own), null);
  assert.equal(ownSiteExternalUrl("https://evil.qilinshuzhi.com/download", own), null);
  assert.equal(ownSiteExternalUrl("https://testflight.apple.com.evil.example/join/x", own), null);
  assert.equal(ownSiteExternalUrl("https://user:pass@qilinshuzhi.com/download", own), null);
  assert.equal(ownSiteExternalUrl("https://evil.example/app", own), null);
  assert.equal(ownSiteExternalUrl("https://tenant.example.com.evil.example/", own), null);
  assert.equal(ownSiteExternalUrl("https://nottenant.example.com/", own), null);
  assert.equal(ownSiteExternalUrl("http://bos.tenant.example.com/app", own), null);
  assert.equal(ownSiteExternalUrl("https://user:pass@bos.tenant.example.com/app", own), null);
  assert.equal(ownSiteExternalUrl("file:///etc/passwd", own), null);
  assert.equal(ownSiteExternalUrl("javascript:alert(1)", own), null);
  assert.equal(ownSiteExternalUrl("not a url", own), null);
  assert.equal(ownSiteExternalUrl("https://bos.tenant.example.com/", "not-a-list"), null);
});

const allowed = ["https://workspace.example", "https://api.example"];

test("allows only signed HTTPS origins and their secure websocket origin", () => {
  assert.equal(remoteRequestAllowed("https://workspace.example/app", allowed), true);
  assert.equal(remoteRequestAllowed("https://api.example/v1/health", allowed), true);
  assert.equal(remoteRequestAllowed("wss://api.example/events", allowed), true);
  assert.equal(remoteRequestAllowed("https://cdn.example/app.js", allowed), false);
  assert.equal(remoteRequestAllowed("ws://api.example/events", allowed), false);
  assert.equal(remoteRequestAllowed("http://workspace.example/app", allowed), false);
});

test("allows inert data URLs and bounded blob URLs but rejects privileged schemes", () => {
  assert.equal(remoteRequestAllowed("data:image/png;base64,AA==", allowed), true);
  assert.equal(remoteRequestAllowed("blob:https://workspace.example/id", allowed), true);
  assert.equal(remoteRequestAllowed("blob:https://other.example/id", allowed), false);
  assert.equal(remoteRequestAllowed("file:///tmp/private", allowed), false);
  assert.equal(remoteRequestAllowed("javascript:alert(1)", allowed), false);
  assert.equal(remoteRequestAllowed("not a url", allowed), false);
});
