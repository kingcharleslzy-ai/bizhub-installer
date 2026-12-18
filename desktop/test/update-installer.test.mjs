import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { access, chmod, mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const require = createRequire(import.meta.url);
const {
  currentMacBundlePath,
  finalizePendingMacUpdate,
  launchWindowsUpdate,
  pendingMacUpdatePath,
  prepareMacUpdate,
} = require("../electron/update-installer.cjs");
const execFileAsync = promisify(execFile);
const TEST_ROOT = path.dirname(fileURLToPath(import.meta.url));

test("derives only a real macOS application bundle path", { skip: process.platform !== "darwin" }, () => {
  assert.equal(
    currentMacBundlePath("/Applications/BizHub Desktop.app/Contents/MacOS/BizHub Desktop"),
    "/Applications/BizHub Desktop.app",
  );
  assert.throws(() => currentMacBundlePath("/tmp/BizHub Desktop"), /desktop_update_macos_bundle_path_invalid/);
});

test("validates macOS preflight, bundle identity, and code signature before installation", { skip: process.platform !== "darwin" }, async () => {
  const root = await mkdtemp(path.join(tmpdir(), "bizhub-macos-update-"));
  const readonlyParent = path.join(root, "readonly");
  try {
    const installedDir = path.join(root, "installed");
    const installedApp = path.join(installedDir, "BizHub Desktop.app");
    const executablePath = path.join(installedApp, "Contents", "MacOS", "BizHub Desktop");
    await mkdir(path.dirname(executablePath), { recursive: true });
    await writeFile(executablePath, "synthetic-current");

    const source = path.join(root, "source");
    const bundle = path.join(source, "BizHub Desktop.app");
    const contents = path.join(bundle, "Contents");
    await mkdir(path.join(contents, "MacOS"), { recursive: true });
    await writeFile(path.join(contents, "MacOS", "BizHub Desktop"), "synthetic");
    await writeFile(path.join(contents, "Info.plist"), `<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>com.bizhub.desktop</string>
<key>CFBundleShortVersionString</key><string>0.1.1</string>
</dict></plist>\n`);
    const archive = path.join(root, "update.zip");
    await execFileAsync("/usr/bin/ditto", ["-c", "-k", "--keepParent", bundle, archive]);

    const codesignCalls = [];
    const matchingCodesign = async (command, args) => {
      codesignCalls.push([command, ...args]);
      if (args[0] === "--verify") return { stdout: "", stderr: "" };
      return {
        stdout: "",
        stderr: "Identifier=com.bizhub.desktop\nTeamIdentifier=ABCDE12345\n",
      };
    };

    const staged = await prepareMacUpdate({
      artifactPath: archive,
      executablePath,
      version: "0.1.1",
      updateRoot: path.join(root, "updates"),
      codesignExecFile: matchingCodesign,
    });
    assert.ok(staged.endsWith("BizHub Desktop.app"));
    assert.deepEqual(codesignCalls.map((call) => call.slice(0, 4)), [
      ["/usr/bin/codesign", "--verify", "--deep", "--strict"],
      ["/usr/bin/codesign", "-dvv", staged],
      ["/usr/bin/codesign", "-dvv", installedApp],
    ]);

    await assert.rejects(
      prepareMacUpdate({
        artifactPath: archive,
        executablePath,
        version: "0.1.2",
        updateRoot: path.join(root, "wrong"),
        codesignExecFile: matchingCodesign,
      }),
      /desktop_update_macos_bundle_identity_invalid/,
    );

    // Unsigned candidate fails closed against the real /usr/bin/codesign binary.
    await assert.rejects(
      prepareMacUpdate({
        artifactPath: archive,
        executablePath,
        version: "0.1.1",
        updateRoot: path.join(root, "unsigned"),
      }),
      /desktop_update_macos_signature_invalid/,
    );

    // Mismatched TeamIdentifier fails closed.
    await assert.rejects(
      prepareMacUpdate({
        artifactPath: archive,
        executablePath,
        version: "0.1.1",
        updateRoot: path.join(root, "mismatch"),
        codesignExecFile: async (_command, args) => {
          if (args[0] === "--verify") return { stdout: "", stderr: "" };
          const team = args[1] === installedApp ? "ABCDE12345" : "ZZZZZ99999";
          return { stdout: "", stderr: `Identifier=com.bizhub.desktop\nTeamIdentifier=${team}\n` };
        },
      }),
      /desktop_update_macos_team_id_mismatch/,
    );

    // Pre-existing rollback backup fails during prepareMacUpdate before workspace teardown.
    const existingBackup = `${installedApp}.bizhub-backup-0.1.1`;
    await mkdir(existingBackup, { recursive: true });
    await assert.rejects(
      prepareMacUpdate({
        artifactPath: archive,
        executablePath,
        version: "0.1.1",
        updateRoot: path.join(root, "backup-exists"),
        codesignExecFile: matchingCodesign,
      }),
      /desktop_update_macos_backup_already_exists/,
    );
    await rm(existingBackup, { recursive: true, force: true });

    // Unwritable destination directory fails during prepareMacUpdate before workspace teardown.
    const readonlyApp = path.join(readonlyParent, "BizHub Desktop.app");
    const readonlyExe = path.join(readonlyApp, "Contents", "MacOS", "BizHub Desktop");
    await mkdir(path.dirname(readonlyExe), { recursive: true });
    await writeFile(readonlyExe, "synthetic-readonly");
    await chmod(readonlyParent, 0o555);
    await assert.rejects(
      prepareMacUpdate({
        artifactPath: archive,
        executablePath: readonlyExe,
        version: "0.1.1",
        updateRoot: path.join(root, "readonly-target"),
        codesignExecFile: matchingCodesign,
      }),
      /desktop_update_macos_destination_not_writable/,
    );
  } finally {
    await chmod(readonlyParent, 0o755).catch(() => {});
    await rm(root, { recursive: true, force: true });
  }
});

test("verifies Windows Authenticode signature and signer thumbprint before launching setup", async () => {
  const thumbprint = "A".repeat(40);
  const spawned = [];
  const spawnImpl = (command, args, options) => {
    spawned.push({ command, args, options });
    return { unref() {} };
  };
  const validExecFile = async (_command, args, options) => {
    assert.ok(args.some((value) => String(value).includes("Get-AuthenticodeSignature")));
    assert.ok(options.env.BIZHUB_UPDATE_CANDIDATE_PATH.endsWith("Setup.exe"));
    assert.ok(options.env.BIZHUB_UPDATE_CURRENT_PATH.endsWith("BizHub Desktop.exe"));
    return {
      stdout: JSON.stringify({
        candidate: { status: "Valid", thumbprint, subject: "CN=Example Publisher" },
        current: { status: "Valid", thumbprint, subject: "CN=Example Publisher" },
      }),
      stderr: "",
    };
  };

  await launchWindowsUpdate({
    artifactPath: "/tmp/Setup.exe",
    executablePath: "/tmp/BizHub Desktop.exe",
    execFileImpl: validExecFile,
    spawnImpl,
  });
  assert.equal(spawned.length, 1);

  await assert.rejects(
    launchWindowsUpdate({
      artifactPath: "/tmp/Setup.exe",
      executablePath: "/tmp/BizHub Desktop.exe",
      execFileImpl: async () => ({
        stdout: JSON.stringify({
          candidate: { status: "NotSigned", thumbprint: "", subject: "" },
          current: { status: "Valid", thumbprint, subject: "CN=Example Publisher" },
        }),
        stderr: "",
      }),
      spawnImpl,
    }),
    /desktop_update_windows_signature_invalid/,
  );

  await assert.rejects(
    launchWindowsUpdate({
      artifactPath: "/tmp/Setup.exe",
      executablePath: "/tmp/BizHub Desktop.exe",
      execFileImpl: async () => ({
        stdout: JSON.stringify({
          candidate: { status: "Valid", thumbprint: "B".repeat(40), subject: "CN=Other" },
          current: { status: "Valid", thumbprint, subject: "CN=Example Publisher" },
        }),
        stderr: "",
      }),
      spawnImpl,
    }),
    /desktop_update_windows_signer_mismatch/,
  );
  assert.equal(spawned.length, 1);

  const signatures = (candidate, current) => async () => ({
    stdout: JSON.stringify({ candidate, current }),
    stderr: "",
  });
  const unsigned = { status: "NotSigned", thumbprint: "", subject: "" };
  const signed = { status: "Valid", thumbprint, subject: "CN=Example Publisher" };

  // Existing unsigned installs rely on the HTTPS manifest and verified SHA-256.
  await launchWindowsUpdate({
    artifactPath: "/tmp/Setup.exe",
    executablePath: "/tmp/BizHub Desktop.exe",
    execFileImpl: signatures(unsigned, unsigned),
    spawnImpl,
  });
  await launchWindowsUpdate({
    artifactPath: "/tmp/Setup.exe",
    executablePath: "/tmp/BizHub Desktop.exe",
    execFileImpl: signatures(signed, unsigned),
    spawnImpl,
  });
  assert.equal(spawned.length, 3);

  for (const [candidate, current] of [
    [{ status: "HashMismatch", thumbprint, subject: "CN=Example Publisher" }, unsigned],
    [unsigned, { status: "HashMismatch", thumbprint, subject: "CN=Example Publisher" }],
  ]) {
    await assert.rejects(
      launchWindowsUpdate({
        artifactPath: "/tmp/Setup.exe",
        executablePath: "/tmp/BizHub Desktop.exe",
        execFileImpl: signatures(candidate, current),
        spawnImpl,
      }),
      /desktop_update_windows_signature_invalid/,
    );
  }
  assert.equal(spawned.length, 3);
});

test("removes the macOS rollback bundle only after exact-version startup", { skip: process.platform !== "darwin" }, async () => {
  const root = await mkdtemp(path.join(tmpdir(), "bizhub-macos-finalize-"));
  try {
    const destination = path.join(root, "BizHub Desktop.app");
    const executablePath = path.join(destination, "Contents", "MacOS", "BizHub Desktop");
    const backup = `${destination}.bizhub-backup-0.1.1`;
    const updateRoot = path.join(root, "updates");
    await mkdir(path.dirname(executablePath), { recursive: true });
    await mkdir(backup, { recursive: true });
    await mkdir(updateRoot, { recursive: true });
    await writeFile(executablePath, "synthetic");
    await writeFile(pendingMacUpdatePath(updateRoot), `${JSON.stringify({
      schema_version: "bizhub.desktop-pending-update.v1",
      expected_version: "0.1.1",
      destination,
      backup,
    })}\n`);
    assert.deepEqual(await finalizePendingMacUpdate({
      executablePath,
      currentVersion: "0.1.1",
      updateRoot,
    }), { status: "finalized" });
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("removes a real asar rollback bundle under Electron's patched fs", { skip: process.platform !== "darwin" }, async () => {
  const root = await mkdtemp(path.join(tmpdir(), "bizhub-electron-asar-finalize-"));
  try {
    const destination = path.join(root, "BizHub Desktop.app");
    const executablePath = path.join(destination, "Contents", "MacOS", "BizHub Desktop");
    const backup = `${destination}.bizhub-backup-0.1.16`;
    const updateRoot = path.join(root, "updates");
    const asarSource = path.join(root, "asar-source");
    const probe = path.join(root, "electron-finalize-probe.cjs");
    await mkdir(path.dirname(executablePath), { recursive: true });
    await mkdir(path.join(backup, "Contents", "Resources"), { recursive: true });
    await mkdir(asarSource, { recursive: true });
    await mkdir(updateRoot, { recursive: true });
    await writeFile(executablePath, "synthetic");
    await writeFile(path.join(asarSource, "index.js"), "module.exports = 'synthetic';\n");
    const { createPackage } = await import("@electron/asar");
    await createPackage(asarSource, path.join(backup, "Contents", "Resources", "app.asar"));
    await writeFile(pendingMacUpdatePath(updateRoot), `${JSON.stringify({
      schema_version: "bizhub.desktop-pending-update.v1",
      expected_version: "0.1.16",
      destination,
      backup,
    })}\n`);
    await writeFile(probe, `
const [modulePath, executablePath, currentVersion, updateRoot] = process.argv.slice(2);
const { finalizePendingMacUpdate } = require(modulePath);
finalizePendingMacUpdate({ executablePath, currentVersion, updateRoot })
  .then((result) => process.stdout.write(JSON.stringify(result)))
  .catch((error) => { console.error(error); process.exitCode = 1; });
`);
    const electronPath = require("electron");
    const installerPath = path.join(TEST_ROOT, "..", "electron", "update-installer.cjs");
    const { stdout } = await execFileAsync(
      electronPath,
      [probe, installerPath, executablePath, "0.1.16", updateRoot],
      { env: { ...process.env, ELECTRON_RUN_AS_NODE: "1" } },
    );
    assert.deepEqual(JSON.parse(stdout), { status: "finalized" });
    await assert.rejects(access(backup), { code: "ENOENT" });
    await assert.rejects(access(pendingMacUpdatePath(updateRoot)), { code: "ENOENT" });
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("retains a macOS pending record that names any non-exact backup path", { skip: process.platform !== "darwin" }, async () => {
  const root = await mkdtemp(path.join(tmpdir(), "bizhub-macos-finalize-path-"));
  try {
    const destination = path.join(root, "BizHub Desktop.app");
    const executablePath = path.join(destination, "Contents", "MacOS", "BizHub Desktop");
    const updateRoot = path.join(root, "updates");
    const unrelated = path.join(root, "unrelated");
    await mkdir(path.dirname(executablePath), { recursive: true });
    await mkdir(unrelated, { recursive: true });
    await mkdir(updateRoot, { recursive: true });
    await writeFile(executablePath, "synthetic");
    await writeFile(pendingMacUpdatePath(updateRoot), `${JSON.stringify({
      schema_version: "bizhub.desktop-pending-update.v1",
      expected_version: "0.1.1",
      destination,
      backup: unrelated,
    })}\n`);
    assert.deepEqual(await finalizePendingMacUpdate({
      executablePath,
      currentVersion: "0.1.1",
      updateRoot,
    }), { status: "retained" });
    await access(unrelated);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});
