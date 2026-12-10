import assert from "node:assert/strict";
import { mkdtemp, readFile, readdir, rm, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import test from "node:test";

const require = createRequire(import.meta.url);
const {
  cloudLoginError,
  erpnextLogoutScript,
  isCloudLogoutRequest,
  loginToErpnext,
  validateCloudLoginInput,
} = require("../electron/cloud-login.cjs");
const {
  clearAccountSession,
  clearRememberedSession,
  legacySavedAccountsFilePath,
  legacyCredentialFilePath,
  loadRememberedSession,
  loadSavedAccounts,
  rememberedSessionFilePath,
  saveAccount,
  savedAccountsFilePath,
  saveRememberedSession,
  setActiveAccount,
  validateRememberedSession,
} = require("../electron/credential-store.cjs");

const SAFE_STORAGE = {
  isEncryptionAvailable: () => true,
  encryptString: (value) => Buffer.from(`safe-storage:${value}`, "utf8"),
  decryptString: (value) => {
    const plaintext = Buffer.from(value).toString("utf8");
    if (!plaintext.startsWith("safe-storage:")) throw new Error("synthetic_decryption_failed");
    return plaintext.slice("safe-storage:".length);
  },
};

const UNAVAILABLE_SAFE_STORAGE = {
  isEncryptionAvailable: () => false,
  encryptString: () => { throw new Error("synthetic_encryption_must_not_run"); },
  decryptString: () => { throw new Error("synthetic_decryption_must_not_run"); },
};

function storeOptions(userDataRoot, safeStorage = SAFE_STORAGE) {
  return { safeStorage, userDataRoot };
}

function jwtWithExpiry(expiresAtSeconds) {
  return [
    Buffer.from(JSON.stringify({ alg: "HS256", typ: "JWT" })).toString("base64url"),
    Buffer.from(JSON.stringify({ exp: expiresAtSeconds, sub: "dashboard-operator" }))
      .toString("base64url"),
    "synthetic-signature",
  ].join(".");
}

const SYNTHETIC_SID = "syntheticErpnextSid0123456789abcdef";

function rememberedFixture(expiresAtSeconds) {
  return {
    accountId: "demo.user",
    session: {
      accountName: "Demo",
      erpnext: { expiresAt: expiresAtSeconds * 1000, sid: SYNTHETIC_SID },
    },
  };
}

// 0.1.30 及以前记住的云端登录：带老后台令牌和权限，ERPNext 会话可有可无。
function legacyRememberedFixture(expiresAtSeconds, { erpnext = true } = {}) {
  return {
    accountId: "demo.user",
    session: {
      accessProfileVersion: 1,
      accountName: "Demo",
      permissions: ["dashboard.read"],
      roles: ["admin"],
      token: jwtWithExpiry(expiresAtSeconds),
      ...(erpnext ? { erpnext: { expiresAt: expiresAtSeconds * 1000, sid: SYNTHETIC_SID } } : {}),
    },
  };
}

test("cloud login accepts one exact account-password form and rejects extra fields", () => {
  assert.deepEqual(validateCloudLoginInput({
    accountId: "demo.user",
    password: "correct cloud password",
    remember: true,
  }), {
    accountId: "demo.user",
    password: "correct cloud password",
    remember: true,
  });
  assert.throws(() => validateCloudLoginInput({
    accountId: "demo.user",
    password: "correct cloud password",
  }), /desktop_cloud_login_shape_invalid/);
  assert.throws(() => validateCloudLoginInput({
    accountId: "demo.user",
    password: "correct cloud password",
    remember: true,
    connectionId: "private-workspace",
  }), /desktop_cloud_login_shape_invalid/);
});

test("cloud login sends the password only to ERPNext in the workspace session", async () => {
  const workspaceUrl = "https://workspace.example.com/app";
  const requests = [];
  const session = {
    fetch: async (url, options) => {
      requests.push({ url, method: options.method, body: JSON.parse(options.body), redirect: options.redirect });
      return new Response(JSON.stringify({ full_name: "Operator" }));
    },
  };
  assert.deepEqual(await loginToErpnext(session, workspaceUrl, "demo.user", "correct cloud password"), {
    ok: true, status: 200, accountName: "Operator",
  });
  assert.deepEqual(requests, [{
    url: "https://workspace.example.com/api/method/login",
    method: "POST",
    body: { usr: "demo.user", pwd: "correct cloud password" },
    redirect: "error",
  }]);
  await assert.rejects(loginToErpnext(session, workspaceUrl, "", "correct cloud password"), /desktop_cloud_account_invalid/);
  assert.equal(cloudLoginError({ ok: true, status: 200 }), null);
  assert.equal(cloudLoginError({ ok: false, status: 401 }), "desktop_cloud_login_invalid");
  assert.equal(cloudLoginError({ ok: false, status: 429 }), "desktop_cloud_login_rate_limited");
  assert.equal(cloudLoginError({ ok: false, status: 0 }), "desktop_cloud_login_failed");

  const logoutScript = erpnextLogoutScript();
  assert.ok(logoutScript.includes("/api/method/logout"));
  assert.equal(logoutScript.includes("/api/auth/"), false);
  assert.ok(logoutScript.includes("localStorage.removeItem"));
});

test("only ERPNext's own logout in an allowed Workspace ends Desktop login", () => {
  const allowedOrigins = ["https://workspace.example.com"];
  assert.equal(isCloudLogoutRequest({
    method: "POST",
    url: "https://workspace.example.com/api/method/logout",
  }, allowedOrigins), true);
  assert.equal(isCloudLogoutRequest({
    method: "GET",
    url: "https://workspace.example.com/api/method/logout?source=desktop",
  }, allowedOrigins), true);
  assert.equal(isCloudLogoutRequest({
    method: "PUT",
    url: "https://workspace.example.com/api/method/logout",
  }, allowedOrigins), false);
  assert.equal(isCloudLogoutRequest({
    method: "POST",
    url: "https://workspace.example.com/api/auth/logout",
  }, allowedOrigins), false);
  assert.equal(isCloudLogoutRequest({
    method: "POST",
    url: "https://untrusted.example.com/api/method/logout",
  }, allowedOrigins), false);
});

test("remembered session stores no password and can be forgotten", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "bizhub-remembered-session-"));
  const expiresAt = Math.floor(Date.now() / 1000) + 3600;
  const remembered = rememberedFixture(expiresAt);
  try {
    await writeFile(legacyCredentialFilePath(root), "legacy-password-ciphertext\n");
    await saveRememberedSession({ remembered, ...storeOptions(root) });
    await saveRememberedSession({ remembered, ...storeOptions(root) });
    const raw = await readFile(savedAccountsFilePath(root), "utf8");
    assert.ok(raw.includes("demo.user"));
    assert.equal(raw.includes(remembered.session.erpnext.sid), false);
    assert.ok(raw.includes("bizhub.desktop-encrypted-session.v1"));
    assert.equal(raw.includes("correct cloud password"), false);
    assert.deepEqual(await loadRememberedSession(storeOptions(root)), remembered);
    if (process.platform !== "win32") {
      assert.equal((await stat(savedAccountsFilePath(root))).mode & 0o777, 0o600);
    }
    await assert.rejects(stat(legacyCredentialFilePath(root)), { code: "ENOENT" });
    assert.deepEqual(await readdir(root), [path.basename(savedAccountsFilePath(root))]);
    await clearRememberedSession(storeOptions(root));
    await assert.rejects(stat(savedAccountsFilePath(root)), { code: "ENOENT" });
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("legacy cloud session migrates once and legacy local entries on disk are skipped cleanly", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "bizhub-saved-accounts-"));
  const now = Date.now();
  const remembered = rememberedFixture(Math.floor(now / 1000) + 3600);
  try {
    await writeFile(rememberedSessionFilePath(root), `${JSON.stringify({
      schema_version: "bizhub.desktop-remembered-session.v1",
      ...remembered,
    })}\n`);
    const migrated = await loadSavedAccounts({ ...storeOptions(root), now });
    assert.equal(migrated.accounts.length, 1);
    assert.equal(migrated.accounts[0].mode, "cloud");
    await assert.rejects(stat(rememberedSessionFilePath(root)), { code: "ENOENT" });

    // Saving a new local-mode account is rejected; existing local entries on disk are skipped on load.
    await assert.rejects(
      saveAccount({
        account: {
          accountId: "local.admin",
          displayName: "Local Admin",
          mode: "local",
          savedAt: new Date(now).toISOString(),
          session: null,
        },
        ...storeOptions(root),
      }),
      /desktop_saved_account_invalid/,
    );
    const existingDisk = JSON.parse(await readFile(savedAccountsFilePath(root), "utf8"));
    existingDisk.activeAccountId = "local.admin";
    existingDisk.accounts.push({
      accountId: "local.admin",
      displayName: "Local Admin",
      mode: "local",
      savedAt: new Date(now).toISOString(),
      session: null,
    });
    await writeFile(savedAccountsFilePath(root), `${JSON.stringify(existingDisk, null, 2)}\n`);
    const loaded = await loadSavedAccounts({ ...storeOptions(root), now });
    assert.deepEqual(loaded.accounts.map((item) => item.accountId), [remembered.accountId]);
    assert.equal(loaded.activeAccountId, remembered.accountId);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("saved-accounts.v2 plaintext sessions migrate once into encrypted v3 storage", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "bizhub-saved-accounts-v2-"));
  const now = Date.now();
  const remembered = rememberedFixture(Math.floor(now / 1000) + 3600);
  try {
    await writeFile(legacySavedAccountsFilePath(root), `${JSON.stringify({
      schema_version: "bizhub.desktop-saved-accounts.v2",
      activeAccountId: remembered.accountId,
      accounts: [{
        accountId: remembered.accountId,
        displayName: remembered.session.accountName,
        mode: "cloud",
        savedAt: new Date(now).toISOString(),
        session: remembered.session,
      }],
    })}\n`);

    const migrated = await loadSavedAccounts({ ...storeOptions(root), now });
    assert.equal(migrated.activeAccountId, remembered.accountId);
    assert.deepEqual(migrated.accounts[0].session, remembered.session);
    const raw = await readFile(savedAccountsFilePath(root), "utf8");
    assert.ok(raw.includes("bizhub.desktop-saved-accounts.v3"));
    assert.equal(raw.includes(remembered.session.erpnext.sid), false);
    await assert.rejects(stat(legacySavedAccountsFilePath(root)), { code: "ENOENT" });
    assert.deepEqual(await readdir(root), [path.basename(savedAccountsFilePath(root))]);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("unavailable safeStorage retains account metadata without persisting a session", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "bizhub-safe-storage-unavailable-"));
  const now = Date.now();
  const remembered = rememberedFixture(Math.floor(now / 1000) + 3600);
  try {
    const saved = await saveAccount({
      account: {
        accountId: remembered.accountId,
        displayName: remembered.session.accountName,
        mode: "cloud",
        savedAt: new Date(now).toISOString(),
        session: remembered.session,
      },
      ...storeOptions(root, UNAVAILABLE_SAFE_STORAGE),
    });
    assert.equal(saved.accounts[0].displayName, remembered.session.accountName);
    assert.equal(saved.accounts[0].session, null);
    const raw = await readFile(savedAccountsFilePath(root), "utf8");
    assert.ok(raw.includes(remembered.accountId));
    assert.equal(raw.includes(remembered.session.erpnext.sid), false);
    assert.equal(JSON.parse(raw).accounts[0].session, null);
    assert.deepEqual(
      await loadSavedAccounts({ ...storeOptions(root, UNAVAILABLE_SAFE_STORAGE), now }),
      saved,
    );
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("expired or malformed remembered ERPNext sessions fail closed; old-client sessions keep only ERPNext", () => {
  const now = Date.now();
  const active = rememberedFixture(Math.floor(now / 1000) + 3600);
  assert.deepEqual(validateRememberedSession(active, { now }), active);

  assert.throws(
    () => validateRememberedSession(rememberedFixture(Math.floor(now / 1000) - 1), { now }),
    /desktop_remembered_session_expired/,
  );
  assert.throws(
    () => validateRememberedSession({
      ...active,
      session: { ...active.session, erpnext: { ...active.session.erpnext, sid: "bad sid!" } },
    }, { now }),
    /desktop_remembered_session_invalid/,
  );

  // 老客户端记住的：老令牌即使已过期，ERPNext 会话还在就接着用；没有 ERPNext 会话的要重输密码。
  const legacy = legacyRememberedFixture(Math.floor(now / 1000) + 3600);
  legacy.session.token = jwtWithExpiry(Math.floor(now / 1000) - 10);
  assert.deepEqual(validateRememberedSession(legacy, { now }), active);
  assert.throws(
    () => validateRememberedSession(legacyRememberedFixture(Math.floor(now / 1000) + 3600, { erpnext: false }), { now }),
    /desktop_remembered_session_expired/,
  );
});

test('superseded credential persistence leaves the previous account file intact', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'bizhub-stale-login-'));
  try {
    const account = { accountId: 'current.user', displayName: 'Current', mode: 'cloud', savedAt: new Date().toISOString(), session: null };
    await saveAccount({ account, ...storeOptions(root) });
    const before = await readFile(savedAccountsFilePath(root));
    let checks = 0;
    await assert.rejects(saveAccount({
      account: { ...account, accountId: 'stale.user' },
      ...storeOptions(root),
      isCurrent: () => ++checks < 2,
    }), /desktop_login_superseded/);
    assert.deepEqual(await readFile(savedAccountsFilePath(root)), before);
    assert.deepEqual(await readdir(root), [path.basename(savedAccountsFilePath(root))]);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("decryption failure preserves other accounts' encrypted sessions across writes and serializes read-modify-write", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "bizhub-preserve-ciphertext-"));
  const now = Date.now();
  const expiresAt = (Math.floor(now / 1000) + 3600) * 1000;
  try {
    const accountA = {
      accountId: "alice.example",
      displayName: "Alice",
      mode: "cloud",
      savedAt: new Date(now).toISOString(),
      session: { accountName: "Alice", erpnext: { expiresAt, sid: "aliceErpnextSid0123456789abcdef" } },
    };
    const accountB = {
      accountId: "bob.example",
      displayName: "Bob",
      mode: "cloud",
      savedAt: new Date(now + 1000).toISOString(),
      session: { accountName: "Bob", erpnext: { expiresAt, sid: "bobErpnextSid0123456789abcdef01" } },
    };
    const accountC = {
      accountId: "carol.example",
      displayName: "Carol",
      mode: "cloud",
      savedAt: new Date(now + 2000).toISOString(),
      session: { accountName: "Carol", erpnext: { expiresAt, sid: "carolErpnextSid0123456789abcdef" } },
    };

    await saveAccount({ account: accountA, ...storeOptions(root) });
    const originalDiskA = JSON.parse(await readFile(savedAccountsFilePath(root), "utf8"))
      .accounts.find((item) => item.accountId === "alice.example").session;
    assert.ok(originalDiskA?.ciphertext);

    const flakyStorage = {
      isEncryptionAvailable: () => true,
      encryptString: SAFE_STORAGE.encryptString,
      decryptString: () => { throw new Error("keychain_prompt_denied"); },
    };
    const afterSaveB = await saveAccount({ account: accountB, ...storeOptions(root, flakyStorage) });
    assert.equal(afterSaveB.accounts.find((item) => item.accountId === "alice.example").session, null);
    assert.deepEqual(
      JSON.parse(await readFile(savedAccountsFilePath(root), "utf8"))
        .accounts.find((item) => item.accountId === "alice.example").session,
      originalDiskA,
    );

    await setActiveAccount({ accountId: "alice.example", ...storeOptions(root, UNAVAILABLE_SAFE_STORAGE) });
    assert.deepEqual(
      JSON.parse(await readFile(savedAccountsFilePath(root), "utf8"))
        .accounts.find((item) => item.accountId === "alice.example").session,
      originalDiskA,
    );

    // Concurrent read-modify-write on the same userDataRoot must preserve both operations.
    await Promise.all([
      saveAccount({ account: accountC, makeActive: false, ...storeOptions(root, flakyStorage) }),
      clearAccountSession({ accountId: "bob.example", ...storeOptions(root, flakyStorage) }),
    ]);

    const recovered = await loadSavedAccounts({ ...storeOptions(root, SAFE_STORAGE), now });
    assert.deepEqual(
      recovered.accounts.find((item) => item.accountId === "alice.example")?.session,
      accountA.session,
    );
    assert.equal(
      recovered.accounts.find((item) => item.accountId === "bob.example")?.session,
      null,
    );
    assert.deepEqual(
      recovered.accounts.find((item) => item.accountId === "carol.example")?.session,
      accountC.session,
    );
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});
