import { containsPrivateMarker } from "../test/support/private-markers.mjs";
import assert from "node:assert/strict";
import { readFile, readdir, stat } from "node:fs/promises";
import { createHash } from "node:crypto";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const asar = require("@electron/asar");
const argv = process.argv.slice(2);
const artifactArgument = argv.shift() || "";
if (argv.length > 0) {
  assert.fail(`artifact_verifier_option_unknown:${argv[0]}`);
}
const artifactRoot = path.resolve(artifactArgument);
assert.ok(artifactArgument, "artifact_root_required");
assert.ok((await stat(artifactRoot)).isDirectory(), "artifact_root_invalid");

async function filesUnder(directory) {
  const output = [];
  for (const entry of await readdir(directory, { withFileTypes: true })) {
    const target = path.join(directory, entry.name);
    if (entry.isDirectory()) output.push(...await filesUnder(target));
    else if (entry.isFile() || entry.isSymbolicLink()) output.push(target);
  }
  return output;
}

const files = await filesUnder(artifactRoot);
const relativeFiles = files.map((value) => path.relative(artifactRoot, value).replaceAll("\\", "/"));
const lowerNames = relativeFiles.map((value) => value.toLowerCase());
const prohibitedExtensions = [".db", ".env", ".map", ".sqlite", ".sqlite3"];
for (const name of lowerNames) {
  assert.ok(!prohibitedExtensions.some((value) => name.endsWith(value)), `prohibited_file:${name}`);
  assert.ok(!/(^|\/)\.env(?:\.|$)/.test(name), `environment_file:${name}`);
}

const runtimeManifests = files.filter(
  (value) => path.basename(value) === "runtime-release-manifest.json",
);
assert.equal(runtimeManifests.length, 0, "legacy_runtime_release_manifest_present");
const runtimeTrustFiles = files.filter(
  (value) => path.basename(value) === "generic-runtime-trust.json",
);
assert.equal(runtimeTrustFiles.length, 0, "legacy_runtime_trust_present");
const legacyRuntimeFiles = relativeFiles.filter(
  (value) => /(?:^|\/)bizhub-runtime(?:\/|\.exe$|$)/i.test(value),
);
assert.deepEqual(legacyRuntimeFiles, [], "legacy_runtime_files_present");

const asarFiles = files.filter((value) => path.basename(value).toLowerCase() === "app.asar");
assert.equal(asarFiles.length, 1, "app_asar_count_invalid");
const asarEntryRecords = asar.listPackage(asarFiles[0]).map((value) => ({
  extractPath: value.replace(/^[/\\]/, ""),
  normalizedPath: value.replaceAll("\\", "/").replace(/^\//, ""),
}));
const asarEntries = asarEntryRecords.map((value) => value.normalizedPath);
const allowedAsarEntry = (value) => (
  value === "dist"
  || value === "dist/renderer"
  || value === "dist/renderer/assets"
  || value === "dist/renderer/index.html"
  || /^dist\/renderer\/assets\/index-[A-Za-z0-9_-]+\.(?:css|js)$/.test(value)
  || value === "electron"
  || value === "node_modules"
  || /^node_modules\/(?:@[^/]+\/)?[^/]+(?:\/|$)/.test(value)
  || [
    "electron/account-directory.cjs",
    "electron/cloud-preload.cjs",
    "electron/cloud-login.cjs",
    "electron/connection-profile.cjs",
    "electron/credential-store.cjs",
    "electron/main.cjs",
    "electron/media-permission.cjs",
    "electron/network-policy.cjs",
    "electron/preferences.cjs",
    "electron/preload.cjs",
    "electron/update-feed.cjs",
    "package.json",
  ].includes(value)
);
for (const entry of asarEntries) assert.ok(allowedAsarEntry(entry), `unexpected_asar_entry:${entry}`);

const strongPrivateTerms = [
  "profile",
  "domain",
  "nameA",
  "nameB",
  "provider",
];
const asarPrivateTerms = [...strongPrivateTerms, "materialA", "materialB"];
const textExtensions = new Set([
  ".cjs", ".css", ".html", ".js", ".json", ".mjs", ".py", ".txt", ".xml", ".yml", ".yaml",
]);
const outerTextFiles = files.filter((value) => textExtensions.has(path.extname(value).toLowerCase()));
for (const file of outerTextFiles) {
  const text = await readFile(file, "utf8");
  for (const term of strongPrivateTerms) {
    assert.ok(!containsPrivateMarker(text, term), `private_marker:${term}:${file}`);
  }
  assert.ok(!text.includes("-----BEGIN " + "PRIVATE KEY-----"), `private_key:${file}`);
}
for (const entry of asarEntryRecords.filter(
  (value) => textExtensions.has(path.extname(value.normalizedPath).toLowerCase()),
)) {
  const text = asar.extractFile(asarFiles[0], entry.extractPath).toString("utf8");
  for (const term of asarPrivateTerms) {
    assert.ok(
      !containsPrivateMarker(text, term),
      `private_asar_marker:${term}:${entry.normalizedPath}`,
    );
  }
  assert.ok(
    !text.includes("-----BEGIN " + "PRIVATE KEY-----"),
    `private_asar_key:${entry.normalizedPath}`,
  );
}

const trustStores = files.filter((value) => path.basename(value) === "trusted-connection-keys.json");
assert.equal(trustStores.length, 1, "packaged_trust_store_count_invalid");
const trustStore = JSON.parse(await readFile(trustStores[0], "utf8"));
const expectedTrustStore = JSON.parse(
  await readFile(path.join(ROOT, "config", "trusted-connection-keys.json"), "utf8"),
);
assert.deepEqual(trustStore, expectedTrustStore, "packaged_trust_store_mismatch");
const accountDirectories = files.filter((value) => path.basename(value) === "account-directory.json");
assert.equal(accountDirectories.length, 1, "account_directory_count_invalid");
const accountDirectory = JSON.parse(await readFile(accountDirectories[0], "utf8"));
const expectedAccountDirectory = JSON.parse(
  await readFile(path.join(ROOT, "config", "account-directory.json"), "utf8"),
);
assert.deepEqual(accountDirectory, expectedAccountDirectory, "packaged_account_directory_mismatch");
const updateChannels = files.filter((value) => path.basename(value) === "update-channel.json");
assert.equal(updateChannels.length, 1, "update_channel_count_invalid");
const updateChannel = JSON.parse(await readFile(updateChannels[0], "utf8"));
const expectedUpdateChannel = JSON.parse(
  await readFile(path.join(ROOT, "config", "update-channel.json"), "utf8"),
);
assert.deepEqual(updateChannel, expectedUpdateChannel, "packaged_update_channel_mismatch");
assert.equal(updateChannel.schema_version, "bizhub.desktop-update-channel.v2");
const packageJson = JSON.parse(asar.extractFile(asarFiles[0], "package.json").toString("utf8"));
assert.deepEqual(Object.keys(packageJson.dependencies || {}), ["electron-updater"], "runtime_dependencies_invalid");
assert.ok(asarEntries.includes("node_modules/electron-updater/package.json"), "electron_updater_missing");
const updateConfigs = files.filter((value) => path.basename(value) === "app-update.yml");
assert.equal(updateConfigs.length, 1, "app_update_config_count_invalid");

for (const sourceName of [
  "account-directory.cjs",
  "cloud-preload.cjs",
  "cloud-login.cjs",
  "connection-profile.cjs",
  "credential-store.cjs",
  "main.cjs",
  "media-permission.cjs",
  "network-policy.cjs",
  "preferences.cjs",
  "preload.cjs",
  "update-feed.cjs",
]) {
  const source = await readFile(path.resolve("electron", sourceName));
  const packaged = asar.extractFile(asarFiles[0], `electron/${sourceName}`);
  assert.equal(
    createHash("sha256").update(packaged).digest("hex"),
    createHash("sha256").update(source).digest("hex"),
    `asar_runtime_source_mismatch:${sourceName}`,
  );
}

const pythonFiles = relativeFiles.filter((value) => /\.(?:py|pyc|pyo)$/i.test(value));
assert.deepEqual(pythonFiles, [], "legacy_python_files_present");

process.stdout.write(`${JSON.stringify({
  status: "ok",
  artifact_root: artifactRoot,
  artifact_files: files.length,
  asar_entries: asarEntries.length,
  trusted_connection_keys: trustStore.keys.length,
  python_files: 0,
  sqlite_files: 0,
  source_maps: 0,
  private_markers: 0,
  legacy_runtime_files: 0,
})}\n`);
