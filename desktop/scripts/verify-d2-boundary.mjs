import { containsPrivateMarker } from "../test/support/private-markers.mjs";
import assert from "node:assert/strict";
import { readdir, readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const SKIP = new Set(["dist", "node_modules", "out"]);
const TEXT_EXTENSIONS = new Set([".cjs", ".css", ".html", ".js", ".json", ".md", ".mjs", ".ps1", ".py", ".txt"]);

async function filesUnder(directory) {
  const output = [];
  for (const entry of await readdir(directory, { withFileTypes: true })) {
    if (SKIP.has(entry.name)) continue;
    const target = path.join(directory, entry.name);
    if (entry.isDirectory()) output.push(...await filesUnder(target));
    else if (entry.isFile()) output.push(target);
  }
  return output;
}

const files = await filesUnder(ROOT);
const relativeFiles = files.map((value) => path.relative(ROOT, value).replaceAll("\\", "/"));
const pythonFiles = relativeFiles.filter((value) => value.endsWith(".py"));
assert.deepEqual(pythonFiles, []);
assert.deepEqual(
  relativeFiles.filter((value) => /\.(?:db|sqlite|sqlite3)$/i.test(value)),
  [],
);
assert.deepEqual(
  relativeFiles.filter((value) => /(?:^|\/)(?:bizhub-runtime|generic-runtime-trust)/i.test(value)),
  [],
);

const inspected = files.filter((value) => (
  path.basename(value) !== "package-lock.json"
  && TEXT_EXTENSIONS.has(path.extname(value).toLowerCase())
));
const combined = (await Promise.all(inspected.map((value) => readFile(value, "utf8")))).join("\n");
for (const term of [
  "profile",
  "domain",
  "materialA",
  "materialB",
  "nameB",
  "provider",
]) {
  assert.ok(!containsPrivateMarker(combined, term), term);
}

const main = await readFile(path.join(ROOT, "electron", "main.cjs"), "utf8");
const preload = await readFile(path.join(ROOT, "electron", "preload.cjs"), "utf8");
const cloudPreload = await readFile(path.join(ROOT, "electron", "cloud-preload.cjs"), "utf8");
for (const prohibited of ["better" + "-sqlite3", "sql" + ".js", "0.0.0.0"]) {
  assert.ok(!`${main}\n${preload}\n${cloudPreload}`.includes(prohibited), prohibited);
}
assert.ok(!main.includes("node:" + "child_process"));
assert.ok(!preload.includes("node:" + "child_process"));
assert.ok(!cloudPreload.includes("node:" + "child_process"));
for (const api of [
  "lookupAccount",
  "loginAccount",
  "resumeAccount",
  "switchAccount",
  "loginEnterprise",
  "forgetRememberedLogin",
  "resetAccountLookup",
  "connectEnterpriseWorkspace",
  "disconnectWorkspace",
  "getState",
  "onStateChange",
]) {
  assert.ok(preload.includes(`${api}:`), api);
}

const packageJson = JSON.parse(await readFile(path.join(ROOT, "package.json"), "utf8"));
assert.equal(packageJson.dependencies, undefined);
assert.equal(packageJson.devDependencies.pyinstaller, undefined);
assert.equal(packageJson.devDependencies["@electron-forge/maker-squirrel"], "8.0.1");
assert.equal(packageJson.devDependencies["@electron/windows-sign"], "1.2.2");
assert.equal(packageJson.devDependencies["extract-zip"], "file:vendor/extract-zip-safe");
const safeExtractor = await readFile(
  path.join(ROOT, "vendor", "extract-zip-safe", "index.js"),
  "utf8",
);
for (const required of [
  "extract_zip_entry_path_invalid",
  "extract_zip_symlink_target_escape",
  "extract_zip_total_size_invalid",
  'flags: "wx"',
]) {
  assert.ok(safeExtractor.includes(required), required);
}
const forgeConfig = await readFile(path.join(ROOT, "forge.config.cjs"), "utf8");
for (const required of [
  "windowsSign",
  "hookModulePath",
  "windows-sign-hook.cjs",
]) {
  assert.ok(forgeConfig.includes(required), required);
}
assert.ok(!forgeConfig.includes("bizhub-runtime"));
assert.ok(!forgeConfig.includes("generic-runtime-trust"));
const windowsSignHook = await readFile(path.join(ROOT, "scripts", "windows-sign-hook.cjs"), "utf8");
assert.ok(windowsSignHook.includes("@electron/windows-sign"));
const trustStore = JSON.parse(await readFile(path.join(ROOT, "config", "trusted-connection-keys.json"), "utf8"));
assert.equal(trustStore.schema_version, "bizhub.desktop-trust-store.v1");
assert.equal(trustStore.keys.length, 1);
assert.equal(trustStore.keys[0].algorithm, "Ed25519");
assert.equal(trustStore.keys[0].key_id, "bizhub-workspace-2026-08");
assert.match(trustStore.keys[0].public_key_pem, /^-----BEGIN PUBLIC KEY-----/);
assert.ok(!trustStore.keys[0].public_key_pem.includes("PRIVATE KEY"));
const accountDirectory = JSON.parse(
  await readFile(path.join(ROOT, "config", "account-directory.json"), "utf8"),
);
assert.deepEqual(accountDirectory, {
  schema_version: "bizhub.desktop-account-directory.v1",
  resolve_url: "https://bizhub-account-directory.38.49.54.254.nip.io:8443/v1/desktop/workspaces/resolve",
});

process.stdout.write(`${JSON.stringify({
  status: "ok",
  scanned_text_files: inspected.length,
  python_source_files: 0,
  sqlite_files: 0,
  trusted_connection_keys: trustStore.keys.length,
  legacy_runtime_files: 0,
  private_markers: 0,
})}\n`);
