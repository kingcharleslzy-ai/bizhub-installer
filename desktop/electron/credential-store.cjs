const { randomBytes } = require("node:crypto");
const { chmod, mkdir, open, readFile, rename, rm } = require("node:fs/promises");
const path = require("node:path");
const { normalizeAccountId } = require("./account-directory.cjs");

const REMEMBERED_SESSION_SCHEMA = "bizhub.desktop-remembered-session.v1";
const REMEMBERED_SESSION_FILE_NAME = "remembered-session.v1.json";
const LEGACY_CREDENTIAL_FILE_NAME = "remembered-login.v1.json";
const LEGACY_SAVED_ACCOUNTS_SCHEMA = "bizhub.desktop-saved-accounts.v2";
const LEGACY_SAVED_ACCOUNTS_FILE_NAME = "saved-accounts.v2.json";
const SAVED_ACCOUNTS_SCHEMA = "bizhub.desktop-saved-accounts.v3";
const SAVED_ACCOUNTS_FILE_NAME = "saved-accounts.v3.json";
const ENCRYPTED_SESSION_SCHEMA = "bizhub.desktop-encrypted-session.v1";
const MAX_SESSION_FILE_BYTES = 192 * 1024;
const MAX_SAVED_ACCOUNTS = 8;
const MAX_ENCRYPTED_SESSION_BYTES = 32 * 1024;

function fail(code) {
  throw new Error(code);
}

function exactKeys(value, expected, code) {
  if (!value || typeof value !== "object" || Array.isArray(value)) fail(code);
  const actual = Object.keys(value).sort();
  const wanted = [...expected].sort();
  if (JSON.stringify(actual) !== JSON.stringify(wanted)) fail(code);
}

function validateStringList(value, code) {
  if (
    !Array.isArray(value)
    || value.length > 128
    || value.some((item) => typeof item !== "string" || !item || item.length > 128)
  ) {
    fail(code);
  }
  return [...value];
}

function localTokenPayload(token) {
  if (
    typeof token !== "string"
    || token.length < 40
    || token.length > 8192
    || !/^[A-Za-z0-9_-]+\.[0-9a-f]{64}$/.test(token)
  ) {
    fail("desktop_local_remembered_session_invalid");
  }
  try {
    const payload = JSON.parse(Buffer.from(token.split(".")[0], "base64url").toString("utf8"));
    exactKeys(
      payload,
      ["auth_version", "expires_at", "purpose", "username"],
      "desktop_local_remembered_session_invalid",
    );
    if (
      payload.purpose !== "remember"
      || typeof payload.username !== "string"
      || !payload.username
      || payload.username.length > 80
      || !Number.isSafeInteger(payload.auth_version)
      || payload.auth_version < 1
      || !Number.isSafeInteger(payload.expires_at)
      || payload.expires_at < 1
    ) {
      fail("desktop_local_remembered_session_invalid");
    }
    return payload;
  } catch (error) {
    if (error instanceof Error && error.message === "desktop_local_remembered_session_invalid") {
      throw error;
    }
    fail("desktop_local_remembered_session_invalid");
  }
}

// 云端工作区的登录凭证就是 ERPNext 的会话凭证（网址上的 sid，会过期、可在 ERPNext 里撤销）。格式不对整份不认。
function validateErpnextSession(value) {
  exactKeys(value, ["expiresAt", "sid"], "desktop_remembered_session_invalid");
  const sid = String(value.sid || "");
  const expiresAt = Number(value.expiresAt);
  if (!/^[A-Za-z0-9]{16,256}$/.test(sid) || !Number.isFinite(expiresAt)) fail("desktop_remembered_session_invalid");
  return { expiresAt, sid };
}

// 记住的云端登录只存显示名和 ERPNext 会话凭证。0.1.30 及以前记住的还带着老后台的令牌和权限：
// 只取其中的 ERPNext 会话接着用、老令牌丢掉；里面没有 ERPNext 会话的，当作过期，要再输一次密码。
const LEGACY_CLOUD_SESSION_KEYS = ["accessProfileVersion", "accountName", "permissions", "roles", "token"];

function validateCloudSession(value, { now = Date.now() } = {}) {
  const has = (key) => value && typeof value === "object" && Object.prototype.hasOwnProperty.call(value, key);
  if (has("token")) {
    exactKeys(value, [...LEGACY_CLOUD_SESSION_KEYS, ...(has("erpnext") ? ["erpnext"] : [])], "desktop_remembered_session_invalid");
  } else {
    exactKeys(value, ["accountName", "erpnext"], "desktop_remembered_session_invalid");
  }
  const accountName = String(value.accountName || "").trim();
  if (!accountName || accountName.length > 128) fail("desktop_remembered_session_invalid");
  const erpnext = has("erpnext") ? validateErpnextSession(value.erpnext) : null;
  if (!erpnext || erpnext.expiresAt <= now + 30_000) fail("desktop_remembered_session_expired");
  return { accountName, erpnext };
}

function validateLocalSession(value, { now = Date.now(), allowExpired = false } = {}) {
  exactKeys(
    value,
    ["authVersion", "expiresAt", "token", "username"],
    "desktop_local_remembered_session_invalid",
  );
  const payload = localTokenPayload(String(value.token || ""));
  const username = String(value.username || "").trim();
  const expiresAt = Number(value.expiresAt);
  const authVersion = Number(value.authVersion);
  if (
    username !== payload.username
    || expiresAt !== payload.expires_at * 1000
    || authVersion !== payload.auth_version
    || (!allowExpired && expiresAt <= now + 30_000)
  ) {
    fail(
      !allowExpired && expiresAt <= now + 30_000
        ? "desktop_local_remembered_session_expired"
        : "desktop_local_remembered_session_invalid",
    );
  }
  return { authVersion, expiresAt, token: String(value.token), username };
}

function validateRememberedSession(value, { now = Date.now() } = {}) {
  exactKeys(value, ["accountId", "session"], "desktop_remembered_session_invalid");
  return {
    accountId: normalizeAccountId(value.accountId),
    session: validateCloudSession(value.session, { now }),
  };
}

function validateSavedAccount(value, { now = Date.now() } = {}) {
  exactKeys(
    value,
    ["accountId", "displayName", "mode", "savedAt", "session"],
    "desktop_saved_account_invalid",
  );
  const accountId = normalizeAccountId(value.accountId);
  const displayName = String(value.displayName || "").trim();
  const savedAt = String(value.savedAt || "");
  if (
    !["cloud", "local"].includes(value.mode)
    || !displayName
    || displayName.length > 128
    || !Number.isFinite(Date.parse(savedAt))
  ) {
    fail("desktop_saved_account_invalid");
  }
  let session = null;
  if (value.session !== null) {
    try {
      session = value.mode === "cloud"
        ? validateCloudSession(value.session, { now })
        : validateLocalSession(value.session, { now });
    } catch (error) {
      if (
        error instanceof Error
        && [
          "desktop_remembered_session_expired",
          "desktop_local_remembered_session_expired",
        ].includes(error.message)
      ) {
        session = null;
      } else {
        throw error;
      }
    }
  }
  return { accountId, displayName, mode: value.mode, savedAt, session };
}

function emptySavedAccounts() {
  return { activeAccountId: null, accounts: [] };
}

function validateSavedAccounts(value, { now = Date.now() } = {}) {
  exactKeys(value, ["accounts", "activeAccountId"], "desktop_saved_accounts_invalid");
  if (!Array.isArray(value.accounts) || value.accounts.length > MAX_SAVED_ACCOUNTS) {
    fail("desktop_saved_accounts_invalid");
  }
  const accounts = value.accounts.map((item) => validateSavedAccount(item, { now }));
  const ids = accounts.map((item) => item.accountId);
  if (new Set(ids).size !== ids.length) fail("desktop_saved_accounts_invalid");
  const activeAccountId = value.activeAccountId === null
    ? null
    : normalizeAccountId(value.activeAccountId);
  if (activeAccountId !== null && !ids.includes(activeAccountId)) {
    fail("desktop_saved_accounts_invalid");
  }
  return { activeAccountId, accounts };
}

function safeStorageAvailable(safeStorage) {
  try {
    return Boolean(
      safeStorage
      && typeof safeStorage.isEncryptionAvailable === "function"
      && typeof safeStorage.encryptString === "function"
      && typeof safeStorage.decryptString === "function"
      && safeStorage.isEncryptionAvailable(),
    );
  } catch {
    return false;
  }
}

function validateEncryptedSession(value) {
  exactKeys(
    value,
    ["ciphertext", "schema_version"],
    "desktop_saved_account_encrypted_session_invalid",
  );
  const ciphertext = String(value.ciphertext || "");
  if (
    value.schema_version !== ENCRYPTED_SESSION_SCHEMA
    || !/^[A-Za-z0-9+/]+={0,2}$/.test(ciphertext)
    || Buffer.from(ciphertext, "base64").length < 1
    || Buffer.from(ciphertext, "base64").length > MAX_ENCRYPTED_SESSION_BYTES
  ) {
    fail("desktop_saved_account_encrypted_session_invalid");
  }
  return ciphertext;
}

function encryptSavedSession(session, safeStorage) {
  if (session === null || !safeStorageAvailable(safeStorage)) return null;
  const encrypted = safeStorage.encryptString(JSON.stringify(session));
  if (!Buffer.isBuffer(encrypted) || encrypted.length < 1 || encrypted.length > MAX_ENCRYPTED_SESSION_BYTES) {
    fail("desktop_saved_account_encryption_failed");
  }
  return {
    schema_version: ENCRYPTED_SESSION_SCHEMA,
    ciphertext: encrypted.toString("base64"),
  };
}

function decryptSavedSession(value, mode, safeStorage, now) {
  if (value === null) return { session: null, preservedEncryptedSession: null };
  const ciphertext = validateEncryptedSession(value);
  const encryptedEnvelope = {
    schema_version: ENCRYPTED_SESSION_SCHEMA,
    ciphertext,
  };
  if (!safeStorageAvailable(safeStorage)) {
    return { session: null, preservedEncryptedSession: encryptedEnvelope };
  }
  let plaintext;
  try {
    plaintext = safeStorage.decryptString(Buffer.from(ciphertext, "base64"));
  } catch {
    return { session: null, preservedEncryptedSession: encryptedEnvelope };
  }
  try {
    const session = JSON.parse(plaintext);
    return {
      session: mode === "cloud"
        ? validateCloudSession(session, { now })
        : validateLocalSession(session, { now }),
      preservedEncryptedSession: null,
    };
  } catch {
    return { session: null, preservedEncryptedSession: null };
  }
}

function serializeSavedAccounts(saved, { safeStorage, now = Date.now(), preservedEncryptedSessions = null } = {}) {
  const normalized = validateSavedAccounts(saved, { now });
  const accounts = normalized.accounts.map((account) => {
    const preserved = account.session === null
      ? (preservedEncryptedSessions?.get(account.accountId) || null)
      : null;
    const encryptedSession = preserved || encryptSavedSession(account.session, safeStorage);
    return {
      disk: { ...account, session: encryptedSession },
      persisted: {
        ...account,
        session: account.session !== null && encryptedSession !== null ? account.session : null,
      },
    };
  });
  return {
    envelope: {
      schema_version: SAVED_ACCOUNTS_SCHEMA,
      activeAccountId: normalized.activeAccountId,
      accounts: accounts.map((account) => account.disk),
    },
    persisted: {
      activeAccountId: normalized.activeAccountId,
      accounts: accounts.map((account) => account.persisted),
    },
  };
}

function deserializeSavedAccountsWithEncrypted(envelope, { safeStorage, now = Date.now() } = {}) {
  exactKeys(
    envelope,
    ["accounts", "activeAccountId", "schema_version"],
    "desktop_saved_accounts_file_invalid",
  );
  if (
    envelope.schema_version !== SAVED_ACCOUNTS_SCHEMA
    || !Array.isArray(envelope.accounts)
    || envelope.accounts.length > MAX_SAVED_ACCOUNTS
  ) {
    fail("desktop_saved_accounts_file_invalid");
  }
  const preservedByAccountId = new Map();
  const accounts = envelope.accounts.map((account) => {
    exactKeys(
      account,
      ["accountId", "displayName", "mode", "savedAt", "session"],
      "desktop_saved_account_invalid",
    );
    const metadata = validateSavedAccount({ ...account, session: null }, { now });
    const { session, preservedEncryptedSession } = decryptSavedSession(
      account.session,
      metadata.mode,
      safeStorage,
      now,
    );
    if (preservedEncryptedSession) {
      preservedByAccountId.set(metadata.accountId, preservedEncryptedSession);
    }
    return {
      ...metadata,
      session,
    };
  });
  const ids = accounts.map((account) => account.accountId);
  if (new Set(ids).size !== ids.length) fail("desktop_saved_accounts_invalid");
  const activeAccountId = envelope.activeAccountId === null
    ? null
    : normalizeAccountId(envelope.activeAccountId);
  if (activeAccountId !== null && !ids.includes(activeAccountId)) {
    fail("desktop_saved_accounts_invalid");
  }
  return { saved: { activeAccountId, accounts }, preservedByAccountId };
}

function rememberedSessionFilePath(userDataRoot) {
  return path.join(path.resolve(userDataRoot), REMEMBERED_SESSION_FILE_NAME);
}

function savedAccountsFilePath(userDataRoot) {
  return path.join(path.resolve(userDataRoot), SAVED_ACCOUNTS_FILE_NAME);
}

function legacySavedAccountsFilePath(userDataRoot) {
  return path.join(path.resolve(userDataRoot), LEGACY_SAVED_ACCOUNTS_FILE_NAME);
}

function legacyCredentialFilePath(userDataRoot) {
  return path.join(path.resolve(userDataRoot), LEGACY_CREDENTIAL_FILE_NAME);
}

async function clearLegacyCredential(userDataRoot) {
  await rm(legacyCredentialFilePath(userDataRoot), { force: true });
}

async function readJsonFile(filePath, missingValue) {
  let raw;
  try {
    raw = await readFile(filePath);
  } catch (error) {
    if (error?.code === "ENOENT") return missingValue;
    throw error;
  }
  if (raw.length < 2 || raw.length > MAX_SESSION_FILE_BYTES) {
    fail("desktop_saved_accounts_file_invalid");
  }
  try {
    return JSON.parse(raw.toString("utf8"));
  } catch {
    fail("desktop_saved_accounts_file_invalid");
  }
}

// Serialize full read-modify-write operations per userDataRoot so concurrent
// reads cannot base writes on a stale snapshot and overwrite each other.
const savedAccountQueues = new Map();
async function withSavedAccountsLock(userDataRoot, task) {
  const root = path.resolve(userDataRoot);
  const previous = savedAccountQueues.get(root) || Promise.resolve();
  const current = previous.catch(() => {}).then(task);
  savedAccountQueues.set(root, current);
  try {
    return await current;
  } finally {
    if (savedAccountQueues.get(root) === current) savedAccountQueues.delete(root);
  }
}

async function persistSavedAccounts({
  saved,
  safeStorage,
  userDataRoot,
  isCurrent = () => true,
  preservedEncryptedSessions = null,
}) {
  if (!isCurrent()) fail("desktop_login_superseded");
  const { envelope, persisted } = serializeSavedAccounts(saved, {
    safeStorage,
    preservedEncryptedSessions,
  });
  await mkdir(path.resolve(userDataRoot), { recursive: true, mode: 0o700 });
  const target = savedAccountsFilePath(userDataRoot);
  const temporary = path.join(
    path.dirname(target),
    `.${path.basename(target)}.${process.pid}.${randomBytes(8).toString("hex")}.tmp`,
  );
  let handle = null;
  try {
    handle = await open(temporary, "wx", 0o600);
    await handle.writeFile(`${JSON.stringify(envelope, null, 2)}\n`, "utf8");
    await handle.sync();
    await handle.close();
    handle = null;
    if (!isCurrent()) fail("desktop_login_superseded");
    await rename(temporary, target);
    await chmod(target, 0o600);
    return persisted;
  } catch (error) {
    await handle?.close().catch(() => {});
    await rm(temporary, { force: true });
    throw error;
  }
}

async function migrateRememberedSession(userDataRoot, now) {
  const legacy = await readJsonFile(rememberedSessionFilePath(userDataRoot), null);
  if (!legacy) return emptySavedAccounts();
  try {
    exactKeys(
      legacy,
      ["accountId", "schema_version", "session"],
      "desktop_remembered_session_file_invalid",
    );
    if (legacy.schema_version !== REMEMBERED_SESSION_SCHEMA) {
      fail("desktop_remembered_session_file_invalid");
    }
    const remembered = validateRememberedSession({
      accountId: legacy.accountId,
      session: legacy.session,
    }, { now });
    return {
      activeAccountId: remembered.accountId,
      accounts: [{
        accountId: remembered.accountId,
        displayName: remembered.session.accountName,
        mode: "cloud",
        savedAt: new Date(now).toISOString(),
        session: remembered.session,
      }],
    };
  } catch {
    return emptySavedAccounts();
  } finally {
    await rm(rememberedSessionFilePath(userDataRoot), { force: true });
  }
}

async function loadSavedAccountsUnlocked({ safeStorage, userDataRoot, now = Date.now() }) {
  await clearLegacyCredential(userDataRoot);
  const envelope = await readJsonFile(savedAccountsFilePath(userDataRoot), null);
  if (envelope) {
    const loaded = deserializeSavedAccountsWithEncrypted(envelope, { safeStorage, now });
    await rm(legacySavedAccountsFilePath(userDataRoot), { force: true });
    return loaded;
  }

  const legacyEnvelope = await readJsonFile(legacySavedAccountsFilePath(userDataRoot), null);
  if (legacyEnvelope) {
    exactKeys(
      legacyEnvelope,
      ["accounts", "activeAccountId", "schema_version"],
      "desktop_saved_accounts_file_invalid",
    );
    if (legacyEnvelope.schema_version !== LEGACY_SAVED_ACCOUNTS_SCHEMA) {
      fail("desktop_saved_accounts_file_invalid");
    }
    const migrated = validateSavedAccounts({
      activeAccountId: legacyEnvelope.activeAccountId,
      accounts: legacyEnvelope.accounts,
    }, { now });
    const persisted = await persistSavedAccounts({
      saved: migrated,
      safeStorage,
      userDataRoot,
    });
    await rm(legacySavedAccountsFilePath(userDataRoot), { force: true });
    return { saved: persisted, preservedByAccountId: new Map() };
  }

  const migrated = await migrateRememberedSession(userDataRoot, now);
  if (!migrated.accounts.length) return { saved: migrated, preservedByAccountId: new Map() };
  const persisted = await persistSavedAccounts({ saved: migrated, safeStorage, userDataRoot });
  return { saved: persisted, preservedByAccountId: new Map() };
}

async function loadSavedAccounts(options) {
  return withSavedAccountsLock(options.userDataRoot, async () => {
    const { saved } = await loadSavedAccountsUnlocked(options);
    return saved;
  });
}

async function saveAccount({ account, makeActive = true, safeStorage, userDataRoot, isCurrent }) {
  const normalized = validateSavedAccount(account);
  return withSavedAccountsLock(userDataRoot, async () => {
    const { saved: current, preservedByAccountId } = await loadSavedAccountsUnlocked({
      safeStorage,
      userDataRoot,
    });
    preservedByAccountId.delete(normalized.accountId);
    const accounts = current.accounts.filter((item) => item.accountId !== normalized.accountId);
    accounts.unshift(normalized);
    return persistSavedAccounts({
      saved: {
        activeAccountId: makeActive ? normalized.accountId : current.activeAccountId,
        accounts: accounts.slice(0, MAX_SAVED_ACCOUNTS),
      },
      safeStorage,
      userDataRoot,
      isCurrent,
      preservedEncryptedSessions: preservedByAccountId,
    });
  });
}

async function setActiveAccount({ accountId, safeStorage, userDataRoot, isCurrent }) {
  const normalized = normalizeAccountId(accountId);
  return withSavedAccountsLock(userDataRoot, async () => {
    const { saved: current, preservedByAccountId } = await loadSavedAccountsUnlocked({
      safeStorage,
      userDataRoot,
    });
    if (!current.accounts.some((item) => item.accountId === normalized)) {
      fail("desktop_saved_account_missing");
    }
    return persistSavedAccounts({
      saved: { ...current, activeAccountId: normalized },
      safeStorage,
      userDataRoot,
      isCurrent,
      preservedEncryptedSessions: preservedByAccountId,
    });
  });
}

async function clearAccountSessionUnlocked({
  accountId,
  removeAccount = false,
  safeStorage,
  userDataRoot,
  isCurrent = () => true,
}) {
  const { saved: current, preservedByAccountId } = await loadSavedAccountsUnlocked({
    safeStorage,
    userDataRoot,
  });
  preservedByAccountId.delete(accountId);
  const accounts = removeAccount
    ? current.accounts.filter((item) => item.accountId !== accountId)
    : current.accounts.map((item) => (
      item.accountId === accountId ? { ...item, session: null } : item
    ));
  const activeAccountId = current.activeAccountId === accountId
    ? (accounts[0]?.accountId || null)
    : current.activeAccountId;
  if (!accounts.length) {
    if (!isCurrent()) fail("desktop_login_superseded");
    await rm(savedAccountsFilePath(userDataRoot), { force: true });
    return emptySavedAccounts();
  }
  return persistSavedAccounts({
    saved: { activeAccountId, accounts },
    safeStorage,
    userDataRoot,
    isCurrent,
    preservedEncryptedSessions: preservedByAccountId,
  });
}

async function clearAccountSession({ accountId, removeAccount = false, safeStorage, userDataRoot, isCurrent = () => true }) {
  const normalized = normalizeAccountId(accountId);
  return withSavedAccountsLock(userDataRoot, async () => clearAccountSessionUnlocked({
    accountId: normalized,
    removeAccount,
    safeStorage,
    userDataRoot,
    isCurrent,
  }));
}

async function saveRememberedSession({ remembered, safeStorage, userDataRoot }) {
  const normalized = validateRememberedSession(remembered);
  return saveAccount({
    account: {
      accountId: normalized.accountId,
      displayName: normalized.session.accountName,
      mode: "cloud",
      savedAt: new Date().toISOString(),
      session: normalized.session,
    },
    safeStorage,
    userDataRoot,
  });
}

async function loadRememberedSession({ safeStorage, userDataRoot, now = Date.now() }) {
  const saved = await loadSavedAccounts({ safeStorage, userDataRoot, now });
  const active = saved.accounts.find((item) => item.accountId === saved.activeAccountId);
  if (!active || active.mode !== "cloud" || !active.session) return null;
  return { accountId: active.accountId, session: active.session };
}

async function clearRememberedSession({ safeStorage, userDataRoot }) {
  return withSavedAccountsLock(userDataRoot, async () => {
    const { saved } = await loadSavedAccountsUnlocked({ safeStorage, userDataRoot });
    if (saved.activeAccountId) {
      await clearAccountSessionUnlocked({
        accountId: saved.activeAccountId,
        removeAccount: true,
        safeStorage,
        userDataRoot,
      });
    }
    await Promise.all([
      rm(rememberedSessionFilePath(userDataRoot), { force: true }),
      clearLegacyCredential(userDataRoot),
    ]);
  });
}

module.exports = {
  LEGACY_CREDENTIAL_FILE_NAME,
  LEGACY_SAVED_ACCOUNTS_FILE_NAME,
  LEGACY_SAVED_ACCOUNTS_SCHEMA,
  MAX_SAVED_ACCOUNTS,
  REMEMBERED_SESSION_FILE_NAME,
  REMEMBERED_SESSION_SCHEMA,
  SAVED_ACCOUNTS_FILE_NAME,
  SAVED_ACCOUNTS_SCHEMA,
  clearAccountSession,
  clearRememberedSession,
  legacyCredentialFilePath,
  legacySavedAccountsFilePath,
  loadRememberedSession,
  loadSavedAccounts,
  localTokenPayload,
  rememberedSessionFilePath,
  saveAccount,
  saveRememberedSession,
  savedAccountsFilePath,
  setActiveAccount,
  validateCloudSession,
  validateLocalSession,
  validateRememberedSession,
  validateSavedAccount,
  validateSavedAccounts,
};
