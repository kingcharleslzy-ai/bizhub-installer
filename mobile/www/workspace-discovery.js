const DIRECTORY_CONFIG_SCHEMA = "bizhub.desktop-account-directory.v1";
const DIRECTORY_REQUEST_SCHEMA = "bizhub.desktop-account-lookup.v1";
const DIRECTORY_RESPONSE_SCHEMA = "bizhub.desktop-workspace-directory-response.v1";
const ENVELOPE_SCHEMA = "bizhub.desktop-connection-envelope.v1";
const TRUST_STORE_SCHEMA = "bizhub.desktop-trust-store.v1";

const ACCOUNT_ID_PATTERN = /^(?:[a-z0-9][a-z0-9._@+-]{2,127}|\+[0-9]{6,20})$/;
const ID_PATTERN = /^[a-z0-9][a-z0-9._-]{2,63}$/;
const VERSION_PATTERN = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;
const MAX_DIRECTORY_RESPONSE_BYTES = 64 * 1024;
const MAX_ACCOUNT_WORKSPACES = 8;

// ASN.1 SPKI DER prefix for Ed25519 public keys (12 bytes + 32-byte raw public key = 44 bytes)
const ED25519_SPKI_PREFIX = new Uint8Array([
  0x30, 0x2a, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65, 0x70, 0x03, 0x21, 0x00,
]);

const textEncoder = new TextEncoder();
const textDecoder = new TextDecoder("utf-8", { fatal: true });

function fail(code) {
  throw new Error(code);
}

function exactKeys(value, expected, code) {
  if (!value || typeof value !== "object" || Array.isArray(value)) fail(code);
  const actual = Object.keys(value).sort();
  const wanted = [...expected].sort();
  if (JSON.stringify(actual) !== JSON.stringify(wanted)) fail(code);
}

export function bytesToHex(bytes) {
  const view = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  let out = "";
  for (let i = 0; i < view.length; i += 1) {
    out += view[i].toString(16).padStart(2, "0");
  }
  return out;
}

export function base64ToBytes(base64) {
  const clean = String(base64 || "").replace(/\s+/g, "");
  if (!clean || !/^[A-Za-z0-9+/]+={0,2}$/.test(clean) || clean.length % 4 === 1) {
    fail("base64_invalid");
  }
  if (typeof Buffer !== "undefined") {
    return new Uint8Array(Buffer.from(clean, "base64"));
  }
  const binary = globalThis.atob(clean);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    out[i] = binary.charCodeAt(i);
  }
  return out;
}

export function base64UrlToBytes(base64Url) {
  if (typeof base64Url !== "string" || !/^[A-Za-z0-9_-]+$/.test(base64Url)) {
    fail("profile_signature_invalid");
  }
  const padded = base64Url
    .replace(/-/g, "+")
    .replace(/_/g, "/")
    .padEnd(Math.ceil(base64Url.length / 4) * 4, "=");
  return base64ToBytes(padded);
}

export function parseEd25519SpkiPem(pem) {
  if (typeof pem !== "string") fail("trust_key_material_invalid");
  const match = /^-----BEGIN PUBLIC KEY-----\s+([A-Za-z0-9+/=\s]+?)\s+-----END PUBLIC KEY-----\s*$/.exec(pem);
  if (!match) fail("trust_key_material_invalid");
  let der;
  try {
    der = base64ToBytes(match[1]);
  } catch {
    fail("trust_key_material_invalid");
  }
  if (der.byteLength !== 44) fail("trust_key_material_invalid");
  for (let i = 0; i < ED25519_SPKI_PREFIX.length; i += 1) {
    if (der[i] !== ED25519_SPKI_PREFIX[i]) fail("trust_key_material_invalid");
  }
  return {
    spkiDer: der,
    rawPublicKey: der.slice(12),
  };
}

export async function sha256Hex(input) {
  const bytes = typeof input === "string" ? textEncoder.encode(input) : input;
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) fail("webcrypto_unavailable");
  const digest = await subtle.digest("SHA-256", bytes);
  return bytesToHex(new Uint8Array(digest));
}

export function normalizeAccountId(value) {
  const normalized = String(value || "").normalize("NFKC").trim().toLowerCase();
  if (!ACCOUNT_ID_PATTERN.test(normalized)) fail("desktop_account_id_invalid");
  return normalized;
}

export async function hashAccountId(accountId) {
  const normalized = normalizeAccountId(accountId);
  return sha256Hex(normalized);
}

export async function workspaceSessionPartition(connectionId, accountId) {
  const connection = String(connectionId || "");
  if (!ID_PATTERN.test(connection)) {
    fail("workspace_connection_id_invalid");
  }
  const account = normalizeAccountId(accountId);
  const digest = await sha256Hex(`${connection}\0${account}`);
  return `persist:workspace-${digest.slice(0, 24)}`;
}

export function canonicalJson(value) {
  if (value === null || typeof value === "boolean" || typeof value === "number") {
    if (typeof value === "number" && !Number.isFinite(value)) fail("profile_non_finite_number");
    return JSON.stringify(value);
  }
  if (typeof value === "string") return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  if (value && typeof value === "object") {
    return `{${Object.keys(value)
      .sort()
      .map((key) => `${JSON.stringify(key)}:${canonicalJson(value[key])}`)
      .join(",")}}`;
  }
  fail("profile_value_not_json");
}

export function signatureInputBytes(envelope) {
  return textEncoder.encode(canonicalJson({
    schema_version: envelope.schema_version,
    key_id: envelope.key_id,
    payload: envelope.payload,
  }));
}

function parseVersion(value, code) {
  const match = VERSION_PATTERN.exec(String(value || ""));
  if (!match) fail(code);
  return match.slice(1).map(Number);
}

function compareVersions(left, right) {
  const leftParts = parseVersion(left, "shell_version_invalid");
  const rightParts = parseVersion(right, "profile_shell_min_version_invalid");
  for (let index = 0; index < 3; index += 1) {
    if (leftParts[index] !== rightParts[index]) return leftParts[index] - rightParts[index];
  }
  return 0;
}

function parseTimestamp(value, code) {
  if (typeof value !== "string" || !value.endsWith("Z")) fail(code);
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) fail(code);
  return parsed;
}

export function parseExactOrigin(value) {
  if (typeof value !== "string" || value.length > 300) fail("profile_origin_invalid");
  let parsed;
  try {
    parsed = new URL(value);
  } catch {
    fail("profile_origin_invalid");
  }
  if (
    parsed.protocol !== "https:"
    || parsed.username
    || parsed.password
    || parsed.pathname !== "/"
    || parsed.search
    || parsed.hash
    || parsed.origin !== value
  ) {
    fail("profile_origin_invalid");
  }
  return parsed.origin;
}

export function normalizeWorkspaceOrigin(input) {
  const raw = String(input || "").trim();
  if (!raw || raw.length > 500) fail("mobile_workspace_url_invalid");
  let parsed;
  try {
    parsed = new URL(raw);
  } catch {
    fail("mobile_workspace_url_invalid");
  }
  if (
    parsed.protocol !== "https:"
    || parsed.username
    || parsed.password
    || parsed.search
    || parsed.hash
    || !parsed.hostname
    || !parsed.hostname.includes(".")
  ) {
    fail("mobile_workspace_url_invalid");
  }
  return parsed.origin;
}

function parseApplicationUrl(value) {
  if (typeof value !== "string" || value.length > 500) fail("profile_application_url_invalid");
  let parsed;
  try {
    parsed = new URL(value);
  } catch {
    fail("profile_application_url_invalid");
  }
  if (
    parsed.protocol !== "https:"
    || parsed.username
    || parsed.password
    || parsed.search
    || parsed.hash
  ) {
    fail("profile_application_url_invalid");
  }
  return parsed;
}

function parseExactHttpsUrl(value, code) {
  let parsed;
  try {
    parsed = new URL(value);
  } catch {
    fail(code);
  }
  if (
    parsed.protocol !== "https:"
    || parsed.username
    || parsed.password
    || parsed.search
    || parsed.hash
  ) {
    fail(code);
  }
  return parsed.toString();
}

export function validateDirectoryConfig(config) {
  exactKeys(config, ["resolve_url", "schema_version"], "desktop_account_directory_shape_invalid");
  if (config.schema_version !== DIRECTORY_CONFIG_SCHEMA) {
    fail("desktop_account_directory_schema_invalid");
  }
  if (config.resolve_url === null) return { resolveUrl: null };
  return {
    resolveUrl: parseExactHttpsUrl(
      config.resolve_url,
      "desktop_account_directory_url_invalid",
    ),
  };
}

function validateTrustStore(trustStore, nowMs) {
  exactKeys(trustStore, ["schema_version", "keys"], "trust_store_shape_invalid");
  if (trustStore.schema_version !== TRUST_STORE_SCHEMA || !Array.isArray(trustStore.keys)) {
    fail("trust_store_shape_invalid");
  }
  const keys = new Map();
  for (const item of trustStore.keys) {
    exactKeys(
      item,
      ["algorithm", "key_id", "public_key_pem", "valid_from", "valid_until"],
      "trust_key_shape_invalid",
    );
    if (!ID_PATTERN.test(item.key_id) || item.algorithm !== "Ed25519") {
      fail("trust_key_identity_invalid");
    }
    if (keys.has(item.key_id)) fail("trust_key_duplicate");
    const validFrom = parseTimestamp(item.valid_from, "trust_key_valid_from_invalid");
    const validUntil = parseTimestamp(item.valid_until, "trust_key_valid_until_invalid");
    if (validFrom >= validUntil) fail("trust_key_window_invalid");
    const keyMaterial = parseEd25519SpkiPem(item.public_key_pem);
    keys.set(item.key_id, {
      ...item,
      ...keyMaterial,
      active: validFrom <= nowMs && nowMs < validUntil,
      validUntilMs: validUntil,
    });
  }
  return keys;
}

export async function signerFingerprint(trustStore, keyId) {
  const signer = trustStore?.keys?.find((item) => item.key_id === keyId);
  if (!signer) fail("profile_signing_key_unknown");
  const { spkiDer } = parseEd25519SpkiPem(signer.public_key_pem);
  return sha256Hex(spkiDer);
}

async function verifyEd25519Signature(spkiDer, rawPublicKey, messageBytes, signatureBytes, fallbackVerify) {
  if (signatureBytes.byteLength !== 64) return false;
  const subtle = globalThis.crypto?.subtle;
  if (subtle) {
    try {
      const cryptoKey = await subtle.importKey(
        "spki",
        spkiDer,
        { name: "Ed25519" },
        false,
        ["verify"],
      );
      return await subtle.verify("Ed25519", cryptoKey, signatureBytes, messageBytes);
    } catch (err) {
      if (typeof fallbackVerify !== "function") {
        throw err;
      }
    }
  }
  if (typeof fallbackVerify === "function") {
    return Boolean(await fallbackVerify(signatureBytes, messageBytes, rawPublicKey));
  }
  fail("ed25519_verifier_unavailable");
}

export async function validateConnectionEnvelope(
  envelope,
  {
    trustStore,
    shellVersion = "0.1.0",
    now = new Date(),
    fallbackVerify,
  },
) {
  exactKeys(
    envelope,
    ["key_id", "payload", "schema_version", "signature"],
    "profile_envelope_shape_invalid",
  );
  if (envelope.schema_version !== ENVELOPE_SCHEMA || !ID_PATTERN.test(envelope.key_id)) {
    fail("profile_envelope_identity_invalid");
  }
  exactKeys(
    envelope.payload,
    [
      "allowed_origins",
      "application_url",
      "connection_id",
      "data_authority_mode",
      "display_name",
      "expires_at",
      "profile_id",
      "runtime_mode",
      "shell_min_version",
    ],
    "profile_payload_shape_invalid",
  );
  const payload = envelope.payload;
  if (!ID_PATTERN.test(payload.connection_id) || !ID_PATTERN.test(payload.profile_id)) {
    fail("profile_payload_identity_invalid");
  }
  if (payload.runtime_mode !== "cloud" || payload.data_authority_mode !== "cloud") {
    fail("profile_cloud_authority_invalid");
  }
  if (
    typeof payload.display_name !== "string"
    || !payload.display_name.trim()
    || payload.display_name.length > 100
  ) {
    fail("profile_display_name_invalid");
  }
  if (
    !Array.isArray(payload.allowed_origins)
    || payload.allowed_origins.length < 1
    || payload.allowed_origins.length > 8
  ) {
    fail("profile_allowed_origins_invalid");
  }
  const allowedOrigins = payload.allowed_origins.map(parseExactOrigin);
  if (new Set(allowedOrigins).size !== allowedOrigins.length) {
    fail("profile_allowed_origins_duplicate");
  }
  const applicationUrl = parseApplicationUrl(payload.application_url);
  if (!allowedOrigins.includes(applicationUrl.origin)) {
    fail("profile_application_origin_not_allowed");
  }
  if (compareVersions(shellVersion, payload.shell_min_version) < 0) {
    fail("profile_shell_version_unsupported");
  }
  const nowMs = now.getTime();
  if (!Number.isFinite(nowMs)) fail("profile_now_invalid");
  const expiresAt = parseTimestamp(payload.expires_at, "profile_expiry_invalid");
  if (expiresAt <= nowMs) fail("profile_expired");

  const keys = validateTrustStore(trustStore, nowMs);
  const trustedKey = keys.get(envelope.key_id);
  if (!trustedKey) fail("profile_signing_key_unknown");
  if (!trustedKey.active) fail("profile_signing_key_inactive");
  if (expiresAt > trustedKey.validUntilMs) fail("profile_expiry_exceeds_signing_key");

  const signatureBytes = base64UrlToBytes(envelope.signature);
  const valid = await verifyEd25519Signature(
    trustedKey.spkiDer,
    trustedKey.rawPublicKey,
    signatureInputBytes(envelope),
    signatureBytes,
    fallbackVerify,
  );
  if (!valid) fail("profile_signature_mismatch");

  return {
    allowedOrigins,
    applicationUrl: applicationUrl.toString(),
    connectionId: payload.connection_id,
    dataAuthorityMode: payload.data_authority_mode,
    displayName: payload.display_name.trim(),
    expiresAt: payload.expires_at,
    profileId: payload.profile_id,
    runtimeMode: payload.runtime_mode,
  };
}

export async function validateDirectoryResponse(
  response,
  {
    trustStore,
    shellVersion = "0.1.0",
    now = new Date(),
    fallbackVerify,
  },
) {
  const hasErpnextUser = Boolean(
    response && typeof response === "object" && Object.prototype.hasOwnProperty.call(response, "erpnext_user"),
  );
  exactKeys(
    response,
    ["schema_version", "workspaces", ...(hasErpnextUser ? ["erpnext_user"] : [])],
    "desktop_account_directory_response_shape_invalid",
  );
  if (
    hasErpnextUser
    && (typeof response.erpnext_user !== "string" || !/^[^\s\u0000-\u001f]{1,256}$/.test(response.erpnext_user))
  ) {
    fail("desktop_account_directory_response_invalid");
  }
  if (
    response.schema_version !== DIRECTORY_RESPONSE_SCHEMA
    || !Array.isArray(response.workspaces)
    || response.workspaces.length > MAX_ACCOUNT_WORKSPACES
  ) {
    fail("desktop_account_directory_response_invalid");
  }
  const seen = new Set();
  const results = [];
  for (const envelope of response.workspaces) {
    const profile = await validateConnectionEnvelope(envelope, {
      trustStore,
      shellVersion,
      now,
      fallbackVerify,
    });
    if (seen.has(profile.connectionId)) fail("desktop_account_workspace_duplicate");
    seen.add(profile.connectionId);
    const fp = await signerFingerprint(trustStore, envelope.key_id);
    results.push({
      envelope,
      profile,
      summary: {
        applicationOrigin: new URL(profile.applicationUrl).origin,
        connectionId: profile.connectionId,
        dataAuthorityMode: profile.dataAuthorityMode,
        displayName: profile.displayName,
        expiresAt: profile.expiresAt,
        profileId: profile.profileId,
        runtimeMode: profile.runtimeMode,
        signerFingerprint: fp,
      },
    });
  }
  return results;
}

async function boundedJsonResponse(response, { controller, deadline }) {
  const contentLength = response.headers?.get?.("content-length") ?? null;
  if (
    contentLength !== null
    && /^\d+$/.test(contentLength)
    && Number(contentLength) > MAX_DIRECTORY_RESPONSE_BYTES
  ) {
    controller.abort();
    if (response.body) void response.body.cancel().catch(() => {});
    fail("desktop_account_directory_response_size_invalid");
  }
  if (!response.body || typeof response.body.getReader !== "function") {
    const rawText = await response.text();
    const rawBytes = textEncoder.encode(rawText);
    if (rawBytes.byteLength < 2 || rawBytes.byteLength > MAX_DIRECTORY_RESPONSE_BYTES) {
      fail("desktop_account_directory_response_size_invalid");
    }
    if (Date.now() > deadline) fail("desktop_account_directory_timeout");
    try {
      return JSON.parse(rawText);
    } catch {
      fail("desktop_account_directory_response_json_invalid");
    }
  }

  const reader = response.body.getReader();
  const chunks = [];
  let received = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    received += value.byteLength;
    if (received > MAX_DIRECTORY_RESPONSE_BYTES) {
      controller.abort();
      void reader.cancel().catch(() => {});
      fail("desktop_account_directory_response_size_invalid");
    }
    chunks.push(value instanceof Uint8Array ? value : new Uint8Array(value));
  }
  if (received < 2) fail("desktop_account_directory_response_size_invalid");
  if (Date.now() > deadline) fail("desktop_account_directory_timeout");
  const merged = new Uint8Array(received);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.byteLength;
  }
  let parsed;
  try {
    parsed = JSON.parse(textDecoder.decode(merged));
  } catch {
    fail("desktop_account_directory_response_json_invalid");
  }
  if (Date.now() > deadline) fail("desktop_account_directory_timeout");
  return parsed;
}

export async function resolveAccountWorkspaces(
  accountId,
  {
    config,
    fetchImpl = globalThis.fetch,
    nativeResolve,
    now = new Date(),
    shellVersion = "0.1.0",
    timeoutMs = 10_000,
    trustStore,
    fallbackVerify,
  },
) {
  const account = normalizeAccountId(accountId);
  const accountSha256 = await sha256Hex(account);
  const { resolveUrl } = validateDirectoryConfig(config);
  if (!resolveUrl) fail("desktop_account_directory_not_configured");
  const controller = new AbortController();
  const deadline = Date.now() + timeoutMs;
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const requestBody = JSON.stringify({
    schema_version: DIRECTORY_REQUEST_SCHEMA,
    account_id: account,
    include_erpnext_user: true,
  });
  try {
    let response;
    if (typeof nativeResolve === "function") {
      const relayed = await nativeResolve({
        url: resolveUrl,
        body: requestBody,
        timeoutMs,
      });
      if (!relayed || typeof relayed.status !== "number") {
        fail("desktop_account_directory_unreachable");
      }
      const bodyText = typeof relayed.bodyText === "string" ? relayed.bodyText : "";
      response = {
        status: relayed.status,
        ok: relayed.status >= 200 && relayed.status < 300,
        headers: {
          get() {
            return null;
          },
        },
        async text() {
          return bodyText;
        },
      };
    } else {
      response = await fetchImpl(resolveUrl, {
        method: "POST",
        redirect: "error",
        signal: controller.signal,
        headers: {
          Accept: "application/json",
          "Content-Type": "application/json",
        },
        body: requestBody,
      });
    }
    if (response.status === 404) {
      if (response.body?.cancel) await response.body.cancel();
      return { accountId: account, accountSha256, status: "not_found", workspaces: [] };
    }
    if (!response.ok) {
      if (response.body?.cancel) await response.body.cancel();
      fail(`desktop_account_directory_http_${response.status}`);
    }
    const body = await boundedJsonResponse(response, { controller, deadline });
    const workspaces = await validateDirectoryResponse(body, {
      trustStore,
      shellVersion,
      now,
      fallbackVerify,
    });
    if (Date.now() > deadline) fail("desktop_account_directory_timeout");
    const erpnextUser = typeof body.erpnext_user === "string" ? body.erpnext_user : null;
    return {
      accountId: account,
      accountSha256,
      status: "resolved",
      workspaces,
      erpnextUser,
    };
  } catch (error) {
    const errorCode = typeof error?.code === "string" ? error.code : error?.message;
    if (errorCode === "desktop_account_directory_timeout") {
      fail("desktop_account_directory_timeout");
    }
    if (
      error instanceof Error
      && /^(desktop_|profile_|trust_|mobile_|native_bridge_)/.test(error.message)
      && error.name !== "AbortError"
    ) {
      throw error;
    }
    if (error?.name === "AbortError" || controller.signal.aborted) {
      fail("desktop_account_directory_timeout");
    }
    fail("desktop_account_directory_unreachable");
  } finally {
    clearTimeout(timer);
  }
}

// 已登录手机出示的一次性登录码（BizHub 手机页“扫码登录别的设备”）：码里是企业工作台的扫码登录确认页网址，带一次性登录码。
// App 打开这页，人点“确认登录”才用码（扫码软件预先打开网址也不会把码用掉）。这里只认这一种网址：https、无账号口令、路径固定、只带 device_key。
export const DEVICE_LOGIN_PATH = "/app/login";
const DEVICE_LOGIN_PARAM = "device_key";

export function parseDeviceLoginLink(rawText) {
  const trimmed = String(rawText || "").trim();
  if (!trimmed || trimmed.length > 500) return null;
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }
  if (parsed.pathname !== DEVICE_LOGIN_PATH || parsed.hash) return null;
  const params = [...parsed.searchParams.keys()];
  const key = parsed.searchParams.get(DEVICE_LOGIN_PARAM) || "";
  if (params.length !== 1 || !/^[A-Za-z0-9]{16,128}$/.test(key)) return null;
  let origin;
  try {
    origin = normalizeWorkspaceOrigin(parsed.origin);
  } catch {
    return null;
  }
  if (parsed.username || parsed.password) return null;
  return {
    origin,
    displayName: new URL(origin).hostname,
    loginUrl: `${origin}${DEVICE_LOGIN_PATH}?${DEVICE_LOGIN_PARAM}=${encodeURIComponent(key)}`,
  };
}

export async function parseWorkspaceQrPayload(
  rawText,
  {
    trustStore,
    shellVersion = "0.1.0",
    now = new Date(),
    fallbackVerify,
  } = {},
) {
  const trimmed = String(rawText || "").trim();
  if (!trimmed) fail("mobile_qr_payload_empty");
  if (trimmed.startsWith("{")) {
    let parsed;
    try {
      parsed = JSON.parse(trimmed);
    } catch {
      fail("mobile_qr_payload_invalid");
    }
    const profile = await validateConnectionEnvelope(parsed, {
      trustStore,
      shellVersion,
      now,
      fallbackVerify,
    });
    return {
      kind: "signed-envelope",
      origin: new URL(profile.applicationUrl).origin,
      displayName: profile.displayName,
      profile,
    };
  }
  const deviceLogin = parseDeviceLoginLink(trimmed);
  if (deviceLogin) {
    return { kind: "device-login", ...deviceLogin, profile: null };
  }
  return {
    kind: "https-origin",
    origin: normalizeWorkspaceOrigin(trimmed),
    displayName: new URL(normalizeWorkspaceOrigin(trimmed)).hostname,
    profile: null,
  };
}

export {
  DIRECTORY_CONFIG_SCHEMA,
  DIRECTORY_REQUEST_SCHEMA,
  DIRECTORY_RESPONSE_SCHEMA,
  ENVELOPE_SCHEMA,
  MAX_ACCOUNT_WORKSPACES,
  MAX_DIRECTORY_RESPONSE_BYTES,
  TRUST_STORE_SCHEMA,
};
