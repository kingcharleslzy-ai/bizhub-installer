import assert from "node:assert/strict";
import { createHash, generateKeyPairSync, sign } from "node:crypto";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import * as ed25519 from "../www/vendor/noble-ed25519.js";

import {
  DIRECTORY_CONFIG_SCHEMA,
  DIRECTORY_REQUEST_SCHEMA,
  DIRECTORY_RESPONSE_SCHEMA,
  ENVELOPE_SCHEMA,
  TRUST_STORE_SCHEMA,
  hashAccountId,
  normalizeAccountId,
  normalizeWorkspaceOrigin,
  parseWorkspaceQrPayload,
  resolveAccountWorkspaces,
  signerFingerprint,
  signatureInputBytes,
  validateConnectionEnvelope,
  validateDirectoryResponse,
  workspaceSessionPartition,
} from "../src/workspace-discovery.js";

const require = createRequire(import.meta.url);
const desktopAccountDirectory = require("../../desktop/electron/account-directory.cjs");

const TEST_DIR = path.dirname(fileURLToPath(import.meta.url));
const MOBILE_ROOT = path.resolve(TEST_DIR, "..");
const REPO_ROOT = path.resolve(MOBILE_ROOT, "..");
const NOW = new Date("2026-09-01T00:00:00Z");

function makeSignedFixture() {
  const keyPair = generateKeyPairSync("ed25519");
  const keyId = "synthetic-mobile-2026";
  const envelope = {
    schema_version: ENVELOPE_SCHEMA,
    key_id: keyId,
    payload: {
      allowed_origins: ["https://workspace.example"],
      application_url: "https://workspace.example/app/",
      connection_id: "synthetic-cloud",
      data_authority_mode: "cloud",
      display_name: "示例云端企业工作区",
      expires_at: "2026-10-01T00:00:00Z",
      profile_id: "generic-profile",
      runtime_mode: "cloud",
      shell_min_version: "0.1.0",
    },
    signature: "",
  };
  envelope.signature = sign(null, Buffer.from(signatureInputBytes(envelope)), keyPair.privateKey)
    .toString("base64url");
  const trustStore = {
    schema_version: TRUST_STORE_SCHEMA,
    keys: [
      {
        algorithm: "Ed25519",
        key_id: keyId,
        public_key_pem: keyPair.publicKey.export({ format: "pem", type: "spki" }),
        valid_from: "2026-01-01T00:00:00Z",
        valid_until: "2027-01-01T00:00:00Z",
      },
    ],
  };
  return {
    envelope,
    trustStore,
    response: {
      schema_version: DIRECTORY_RESPONSE_SCHEMA,
      workspaces: [envelope],
      erpnext_user: "alice@company.example",
    },
  };
}

test("normalizes account identifiers, emails, and phones and computes exact SHA-256 hash", async () => {
  assert.equal(normalizeAccountId("  Alice@Company.Example  "), "alice@company.example");
  assert.equal(normalizeAccountId("13800138000"), "13800138000");
  assert.equal(normalizeAccountId("+8613800138000"), "+8613800138000");

  const expectedHash = createHash("sha256").update("alice@company.example").digest("hex");
  assert.equal(await hashAccountId("  ALICE@COMPANY.EXAMPLE "), expectedHash);

  const mobilePartition = await workspaceSessionPartition("synthetic-cloud", "Alice@Company.Example");
  const desktopPartition = desktopAccountDirectory.workspaceSessionPartition(
    "synthetic-cloud",
    "Alice@Company.Example",
  );
  assert.equal(mobilePartition, desktopPartition);

  for (const invalid of ["ab", "has space", "https://example.com", "a".repeat(129)]) {
    assert.throws(() => normalizeAccountId(invalid), /desktop_account_id_invalid/);
  }
});

test("matches desktop trusted-connection-keys.json Ed25519 fingerprint byte-for-byte", async () => {
  const desktopTrust = JSON.parse(
    await readFile(path.join(REPO_ROOT, "desktop", "config", "trusted-connection-keys.json"), "utf8"),
  );
  const mobileTrust = JSON.parse(
    await readFile(path.join(MOBILE_ROOT, "config", "trusted-connection-keys.json"), "utf8"),
  );
  assert.deepEqual(mobileTrust, desktopTrust);

  const desktopFp = desktopAccountDirectory.signerFingerprint(desktopTrust, "bizhub-workspace-2026-08");
  const mobileFp = await signerFingerprint(mobileTrust, "bizhub-workspace-2026-08");
  assert.equal(mobileFp, desktopFp);
  assert.match(mobileFp, /^[0-9a-f]{64}$/);
});

test("verifies signed Ed25519 connection envelope via WebCrypto and noble fallback and blocks tampering", async () => {
  const { envelope, trustStore, response } = makeSignedFixture();
  const profile = await validateConnectionEnvelope(envelope, {
    trustStore,
    shellVersion: "0.1.0",
    now: NOW,
  });
  assert.equal(profile.applicationUrl, "https://workspace.example/app/");
  assert.equal(profile.displayName, "示例云端企业工作区");

  // Also test pure @noble/ed25519 fallback path directly
  const nobleResult = await ed25519.verifyAsync(
    Buffer.from(envelope.signature, "base64url"),
    signatureInputBytes(envelope),
    createHash("sha256") ? trustStore.keys[0] && Buffer.from(
      trustStore.keys[0].public_key_pem
        .replace(/-----BEGIN PUBLIC KEY-----|-----END PUBLIC KEY-----|\s+/g, ""),
      "base64",
    ).subarray(12) : new Uint8Array(),
  );
  assert.equal(nobleResult, true);

  // Tampered origin must be rejected
  const tampered = structuredClone(envelope);
  tampered.payload.application_url = "https://attacker.example/app/";
  tampered.payload.allowed_origins = ["https://attacker.example"];
  await assert.rejects(
    validateConnectionEnvelope(tampered, { trustStore, shellVersion: "0.1.0", now: NOW }),
    /profile_signature_mismatch/,
  );

  // Expired envelope must be rejected
  await assert.rejects(
    validateConnectionEnvelope(envelope, {
      trustStore,
      shellVersion: "0.1.0",
      now: new Date("2026-11-01T00:00:00Z"),
    }),
    /profile_expired/,
  );

  const verifiedList = await validateDirectoryResponse(response, {
    trustStore,
    shellVersion: "0.1.0",
    now: NOW,
  });
  assert.equal(verifiedList.length, 1);
  assert.equal(verifiedList[0].summary.applicationOrigin, "https://workspace.example");
});

test("resolves workspaces over neutral POST /v1/desktop/workspaces/resolve without leaking password", async () => {
  const { response, trustStore } = makeSignedFixture();
  let captured;
  const resolved = await resolveAccountWorkspaces("Alice@Company.Example", {
    config: {
      schema_version: DIRECTORY_CONFIG_SCHEMA,
      resolve_url: "https://directory.example/v1/desktop/workspaces/resolve",
    },
    trustStore,
    shellVersion: "0.1.0",
    now: NOW,
    fetchImpl: async (url, init) => {
      captured = { url, body: JSON.parse(init.body) };
      return new Response(JSON.stringify(response), { status: 200 });
    },
  });

  assert.equal(resolved.status, "resolved");
  assert.equal(resolved.accountId, "alice@company.example");
  assert.equal(resolved.accountSha256, createHash("sha256").update("alice@company.example").digest("hex"));
  assert.equal(resolved.erpnextUser, "alice@company.example");
  assert.equal(resolved.workspaces[0].summary.applicationOrigin, "https://workspace.example");
  assert.deepEqual(captured.body, {
    schema_version: DIRECTORY_REQUEST_SCHEMA,
    account_id: "alice@company.example",
    include_erpnext_user: true,
  });

  // Also verify nativeResolve relay path (used by iOS/Android/HarmonyOS local shell with CapacitorHttp disabled):
  // native returns { status, bodyText }, while JS still runs full SHA-256 + Ed25519 signature verification!
  let relayCaptured = null;
  let browserFetchCalled = false;
  const relayed = await resolveAccountWorkspaces("Alice@Company.Example", {
    config: {
      schema_version: DIRECTORY_CONFIG_SCHEMA,
      resolve_url: "https://directory.example/v1/desktop/workspaces/resolve",
    },
    trustStore,
    shellVersion: "0.1.0",
    now: NOW,
    fetchImpl: async () => {
      browserFetchCalled = true;
      throw new Error("browser fetch must not be called when nativeResolve is present");
    },
    nativeResolve: async ({ url, body }) => {
      relayCaptured = { url, body: JSON.parse(body) };
      return { status: 200, bodyText: JSON.stringify(response) };
    },
  });
  assert.equal(browserFetchCalled, false);
  assert.equal(relayed.status, "resolved");
  assert.equal(relayed.workspaces[0].summary.applicationOrigin, "https://workspace.example");
  assert.equal(relayCaptured.url, "https://directory.example/v1/desktop/workspaces/resolve");
  assert.deepEqual(relayCaptured.body, {
    schema_version: DIRECTORY_REQUEST_SCHEMA,
    account_id: "alice@company.example",
    include_erpnext_user: true,
  });

  // Tampered response through nativeResolve MUST still fail Ed25519 verification in JS!
  const tamperedResp = structuredClone(response);
  tamperedResp.workspaces[0].payload.application_url = "https://evil.example/app/";
  tamperedResp.workspaces[0].payload.allowed_origins = ["https://evil.example"];
  await assert.rejects(
    resolveAccountWorkspaces("Alice@Company.Example", {
      config: {
        schema_version: DIRECTORY_CONFIG_SCHEMA,
        resolve_url: "https://directory.example/v1/desktop/workspaces/resolve",
      },
      trustStore,
      shellVersion: "0.1.0",
      now: NOW,
      nativeResolve: async () => ({ status: 200, bodyText: JSON.stringify(tamperedResp) }),
    }),
    /profile_signature_mismatch/,
  );
});

test("validates manual HTTPS workspace URLs and signed QR payloads", async () => {
  assert.equal(normalizeWorkspaceOrigin("https://bos.example.com/mobile/today"), "https://bos.example.com");
  assert.equal(normalizeWorkspaceOrigin("https://bos.example.com:8443/app/"), "https://bos.example.com:8443");
  for (const bad of [
    "http://bos.example.com",
    "https://user:pass@bos.example.com",
    "https://bos.example.com?token=secret",
    "javascript:alert(1)",
  ]) {
    assert.throws(() => normalizeWorkspaceOrigin(bad), /mobile_workspace_url_invalid/);
  }

  const { envelope, trustStore } = makeSignedFixture();
  const qrSigned = await parseWorkspaceQrPayload(JSON.stringify(envelope), {
    trustStore,
    shellVersion: "0.1.0",
    now: NOW,
  });
  assert.equal(qrSigned.kind, "signed-envelope");
  assert.equal(qrSigned.origin, "https://workspace.example");

  const qrUrl = await parseWorkspaceQrPayload("https://enterprise.example.org/app/");
  assert.equal(qrUrl.kind, "https-origin");
  assert.equal(qrUrl.origin, "https://enterprise.example.org");
});
