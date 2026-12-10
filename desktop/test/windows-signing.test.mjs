import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import test from "node:test";

const require = createRequire(import.meta.url);
const configPath = require.resolve("../forge.config.cjs");
const signingKeys = [
  "BIZHUB_REQUIRE_WINDOWS_SIGNING",
  "BIZHUB_WINDOWS_CERTIFICATE_FILE",
  "BIZHUB_WINDOWS_CERTIFICATE_PASSWORD",
  "BIZHUB_WINDOWS_CERTIFICATE_SHA1",
  "BIZHUB_WINDOWS_SIGNING_MODE",
];

function loadForgeConfig(environment = {}) {
  const previous = Object.fromEntries(signingKeys.map((key) => [key, process.env[key]]));
  for (const key of signingKeys) delete process.env[key];
  Object.assign(process.env, environment);
  delete require.cache[configPath];
  try {
    return require(configPath);
  } finally {
    delete require.cache[configPath];
    for (const key of signingKeys) {
      if (previous[key] === undefined) delete process.env[key];
      else process.env[key] = previous[key];
    }
  }
}

test("Windows signing gate fails closed without both certificate inputs", () => {
  assert.throws(
    () => loadForgeConfig({ BIZHUB_REQUIRE_WINDOWS_SIGNING: "1" }),
    /desktop_windows_signing_credentials_missing/,
  );
});

test("production store identity uses exact native SignTool selection without exporting a private key", () => {
  const options = require("../scripts/windows-sign-options.cjs");
  const identity = "A".repeat(40);
  const result = options({ BIZHUB_WINDOWS_SIGNING_MODE: "production", BIZHUB_WINDOWS_CERTIFICATE_SHA1: identity });
  assert.equal(result.certificateFile, undefined);
  assert.equal(result.certificatePassword, undefined);
  assert.equal(result.signWithParams, `/sha1 ${identity} /s My /fd SHA256 /tr http://timestamp.digicert.com /td SHA256`);
  assert.throws(() => options({ BIZHUB_WINDOWS_SIGNING_MODE: "synthetic-ci", BIZHUB_WINDOWS_CERTIFICATE_SHA1: identity }), /identity_invalid/);
  assert.throws(() => options({ BIZHUB_WINDOWS_SIGNING_MODE: "production", BIZHUB_WINDOWS_CERTIFICATE_SHA1: "bad /a" }), /identity_invalid/);
});

test("Windows packaging signs the shell and Squirrel installer with sha256", () => {
  const config = loadForgeConfig({
    BIZHUB_REQUIRE_WINDOWS_SIGNING: "1",
    BIZHUB_WINDOWS_CERTIFICATE_FILE: "synthetic.pfx",
    BIZHUB_WINDOWS_CERTIFICATE_PASSWORD: "synthetic-password",
  });
  assert.deepEqual(config.packagerConfig.windowsSign.hashes, ["sha256"]);
  assert.match(config.packagerConfig.windowsSign.hookModulePath, /windows-sign-hook\.cjs$/);
  const squirrel = config.makers.find((maker) => maker.name === "@electron-forge/maker-squirrel");
  assert.deepEqual(squirrel.config.windowsSign.hashes, ["sha256"]);
  assert.equal(
    squirrel.config.windowsSign.hookModulePath,
    config.packagerConfig.windowsSign.hookModulePath,
  );
  assert.equal(squirrel.config.certificateFile, undefined);
  assert.equal(
    config.packagerConfig.ignore.some((pattern) => pattern.test("/electron-windows-sign.log")),
    true,
  );
});

test("R1 signed candidate packages Windows through make:windows-release without legacy local runtime", () => {
  const workflow = readFileSync(
    new URL("../../.github/workflows/desktop-r1-signed-candidate.yml", import.meta.url),
    "utf8",
  );
  assert.match(workflow, /make:windows-release/);
  assert.doesNotMatch(workflow, /npm run make:windows(?:\s|$)/m);
  assert.doesNotMatch(workflow, /prepare-signed-windows-runtime|generic-runtime-trust/);
});

test("Windows install smoke checks that installation leaves no local-instance or legacy runtime", () => {
  const source = readFileSync(
    new URL("../scripts/windows-installer-smoke.ps1", import.meta.url),
    "utf8",
  );
  assert.match(source, /Join-Path \$defaultUserData "local-instance"/);
  assert.match(source, /desktop_windows_install_created_local_instance/);
  assert.match(source, /desktop_windows_legacy_runtime_present/);
  assert.doesNotMatch(source, /Where-Object \{ \$_\.Extension -in/);
});

test("Windows evidence requires exactly one full Squirrel package", () => {
  const workflow = readFileSync(
    new URL("../../.github/workflows/desktop-r1-release.yml", import.meta.url),
    "utf8",
  );
  assert.match(workflow, /\$nupkgs\.Count -ne 1/);
  assert.doesNotMatch(workflow, /Select-Object -Single/);
});
