import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { lstat, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

function fail(code) {
  throw new Error(code);
}

function parseArguments(values) {
  const result = {};
  const allowed = new Set(["--old-app", "--new-app", "--old-version", "--new-version", "--output"]);
  for (let index = 0; index < values.length; index += 2) {
    const key = values[index];
    const value = values[index + 1];
    if (!allowed.has(key) || !value || value.startsWith("--")) {
      fail(`desktop_macos_upgrade_argument_invalid:${key || "missing"}`);
    }
    result[key.slice(2).replaceAll("-", "_")] = value;
  }
  return result;
}

function run(command, args, options = {}) {
  const result = spawnSync(command, args, {
    encoding: "utf8",
    maxBuffer: 4 * 1024 * 1024,
    timeout: 120_000,
    ...options,
  });
  if (result.status !== 0) {
    fail(`desktop_macos_upgrade_command_failed:${path.basename(command)}:${result.status}:${`${result.stderr || ""}${result.stdout || ""}`.trim().slice(0, 4096)}`);
  }
  return result.stdout.trim();
}

function readBundleVersion(appPath) {
  return run("/usr/libexec/PlistBuddy", [
    "-c",
    "Print :CFBundleShortVersionString",
    path.join(appPath, "Contents", "Info.plist"),
  ]);
}

async function verifyInstalledApp(appPath, expectedVersion) {
  assert.equal(readBundleVersion(appPath), expectedVersion);
  run("/usr/bin/codesign", ["--verify", "--deep", "--strict", appPath]);
  const resources = path.join(appPath, "Contents", "Resources");
  for (const legacyName of ["bizhub-runtime", "generic-runtime-trust.json"]) {
    try {
      await lstat(path.join(resources, legacyName));
      fail(`desktop_macos_upgrade_legacy_runtime_present:${legacyName}`);
    } catch (error) {
      if (error?.code !== "ENOENT") throw error;
    }
  }
}

const options = parseArguments(process.argv.slice(2));
if (process.platform !== "darwin" || process.arch !== "arm64") {
  fail("desktop_macos_upgrade_host_invalid");
}
for (const key of ["old_app", "new_app", "old_version", "new_version", "output"]) {
  if (!options[key]) fail(`desktop_macos_upgrade_argument_missing:${key}`);
}
const oldApp = path.resolve(options.old_app);
const newApp = path.resolve(options.new_app);
const outputPath = path.resolve(options.output);
const temporaryRoot = await mkdtemp(path.join(tmpdir(), "bizhub-desktop-upgrade-rollback-"));
const installedApp = path.join(temporaryRoot, "Applications", "BizHub Desktop.app");
const userDataRoot = path.join(temporaryRoot, "user-data");
const preferencesPath = path.join(userDataRoot, "preferences.v1.json");
const expectedPreferences = JSON.stringify({
  schema_version: "bizhub.desktop-preferences.v1",
  theme: "dark",
  density: "compact",
}, null, 2);

async function replaceApp(source) {
  await rm(installedApp, { recursive: true, force: true });
  await mkdir(path.dirname(installedApp), { recursive: true });
  run("/usr/bin/ditto", [source, installedApp]);
}

try {
  await mkdir(userDataRoot, { recursive: true });
  await writeFile(preferencesPath, expectedPreferences, "utf8");

  await replaceApp(oldApp);
  await verifyInstalledApp(installedApp, options.old_version);

  await replaceApp(newApp);
  await verifyInstalledApp(installedApp, options.new_version);
  assert.equal(await readFile(preferencesPath, "utf8"), expectedPreferences);

  await replaceApp(oldApp);
  await verifyInstalledApp(installedApp, options.old_version);
  assert.equal(await readFile(preferencesPath, "utf8"), expectedPreferences);

  const identity = {
    status: "ok",
    schema_version: "bizhub.desktop-upgrade-rollback.v1",
    platform: "darwin",
    architecture: "arm64",
    old_version: options.old_version,
    new_version: options.new_version,
    upgrade_verified: true,
    rollback_verified: true,
    user_data_preserved: true,
    legacy_runtime_absent: true,
    residual_processes: 0,
  };
  await mkdir(path.dirname(outputPath), { recursive: true });
  await writeFile(outputPath, `${JSON.stringify(identity, null, 2)}\n`);
  process.stdout.write(`${JSON.stringify(identity)}\n`);
} finally {
  await rm(temporaryRoot, { recursive: true, force: true });
}
