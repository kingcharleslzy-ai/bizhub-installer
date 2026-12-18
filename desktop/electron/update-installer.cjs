const { execFile, spawn } = require("node:child_process");
const { constants } = require("node:fs");
const { access, mkdir, readFile, realpath, rm, stat, writeFile } = require("node:fs/promises");
const path = require("node:path");
const { promisify } = require("node:util");

const execFileAsync = promisify(execFile);
const MAX_PENDING_BYTES = 64 * 1024;
const MAC_BUNDLE_ID = "com.bizhub.desktop";

function rollbackFileSystem() {
  if (!process.versions.electron) return { rm };
  const originalFileSystem = require("original-fs");
  if (typeof originalFileSystem.promises?.rm !== "function") {
    throw new Error("desktop_update_original_fs_unavailable");
  }
  return originalFileSystem.promises;
}

function currentMacBundlePath(executablePath) {
  if (typeof executablePath !== "string" || !executablePath.trim()) {
    throw new Error("desktop_update_macos_bundle_path_invalid");
  }
  const executable = path.resolve(executablePath);
  const marker = `${path.sep}Contents${path.sep}MacOS${path.sep}`;
  const markerIndex = executable.indexOf(marker);
  if (markerIndex < 1) throw new Error("desktop_update_macos_bundle_path_invalid");
  const bundle = executable.slice(0, markerIndex);
  if (!bundle.endsWith(".app")) throw new Error("desktop_update_macos_bundle_path_invalid");
  return bundle;
}

function pendingMacUpdatePath(updateRoot) {
  return path.join(updateRoot, "pending-macos-update.json");
}

async function checkMacUpdateTarget({ executablePath, version }) {
  const destination = currentMacBundlePath(executablePath);
  const backup = `${destination}.bizhub-backup-${version}`;
  try {
    await access(path.dirname(destination), constants.W_OK);
    await access(destination, constants.W_OK);
  } catch (error) {
    if (["EACCES", "EPERM", "EROFS"].includes(error?.code)) {
      throw new Error("desktop_update_macos_destination_not_writable");
    }
    throw error;
  }
  try {
    await access(backup);
    throw new Error("desktop_update_macos_backup_already_exists");
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }
  return { destination, backup };
}

function parseMacCodeSignature(output) {
  const identifier = /^Identifier=(.+)$/m.exec(output)?.[1]?.trim() || "";
  const rawTeamId = /^TeamIdentifier=(.+)$/m.exec(output)?.[1]?.trim() || "";
  const teamId = rawTeamId === "not set" ? "" : rawTeamId;
  return { identifier, teamId };
}

async function readMacCodeSignature(bundlePath, execFileImpl = execFileAsync) {
  try {
    const { stdout = "", stderr = "" } = await execFileImpl("/usr/bin/codesign", ["-dvv", bundlePath], {
      maxBuffer: 2 * 1024 * 1024,
    });
    return parseMacCodeSignature(`${stdout}\n${stderr}`);
  } catch {
    throw new Error("desktop_update_macos_signature_invalid");
  }
}

async function verifyMacBundleSignature({ candidateBundle, currentBundle, execFileImpl = execFileAsync }) {
  try {
    await execFileImpl("/usr/bin/codesign", ["--verify", "--deep", "--strict", candidateBundle], {
      maxBuffer: 2 * 1024 * 1024,
    });
  } catch {
    throw new Error("desktop_update_macos_signature_invalid");
  }
  const candidate = await readMacCodeSignature(candidateBundle, execFileImpl);
  if (candidate.identifier !== MAC_BUNDLE_ID) {
    throw new Error("desktop_update_macos_signature_invalid");
  }
  const current = await readMacCodeSignature(currentBundle, execFileImpl);
  if (!current.teamId || !candidate.teamId || candidate.teamId !== current.teamId) {
    throw new Error("desktop_update_macos_team_id_mismatch");
  }
  return { candidate, current };
}

async function prepareMacUpdate({
  artifactPath,
  executablePath,
  version,
  updateRoot,
  codesignExecFile = execFileAsync,
}) {
  const { destination } = await checkMacUpdateTarget({ executablePath, version });
  const stagingRoot = path.join(updateRoot, "staged", version);
  await rm(stagingRoot, { recursive: true, force: true });
  await mkdir(stagingRoot, { recursive: true, mode: 0o700 });
  try {
    const { stdout: archiveList } = await execFileAsync("/usr/bin/unzip", ["-Z1", artifactPath], {
      maxBuffer: 8 * 1024 * 1024,
    });
    const entries = archiveList.split(/\r?\n/).filter(Boolean);
    if (entries.length === 0 || entries.length > 50_000) {
      throw new Error("desktop_update_macos_archive_entries_invalid");
    }
    for (const entry of entries) {
      const parts = entry.split("/").filter(Boolean);
      if (
        entry.startsWith("/")
        || entry.includes("\\")
        || parts.includes("..")
        || (!entry.startsWith("BizHub Desktop.app/") && !entry.startsWith("__MACOSX/"))
      ) throw new Error("desktop_update_macos_archive_path_invalid");
    }
    await execFileAsync("/usr/bin/ditto", ["-x", "-k", artifactPath, stagingRoot]);
    const stagedBundle = path.join(stagingRoot, "BizHub Desktop.app");
    const resolvedRoot = await realpath(stagingRoot);
    const resolvedBundle = await realpath(stagedBundle);
    if (!resolvedBundle.startsWith(`${resolvedRoot}${path.sep}`)) {
      throw new Error("desktop_update_macos_staging_path_invalid");
    }
    const infoPlist = path.join(resolvedBundle, "Contents", "Info.plist");
    const [{ stdout: bundleId }, { stdout: bundleVersion }] = await Promise.all([
      execFileAsync("/usr/libexec/PlistBuddy", ["-c", "Print :CFBundleIdentifier", infoPlist]),
      execFileAsync("/usr/libexec/PlistBuddy", ["-c", "Print :CFBundleShortVersionString", infoPlist]),
    ]);
    if (bundleId.trim() !== MAC_BUNDLE_ID || bundleVersion.trim() !== version) {
      throw new Error("desktop_update_macos_bundle_identity_invalid");
    }
    await verifyMacBundleSignature({
      candidateBundle: resolvedBundle,
      currentBundle: destination,
      execFileImpl: codesignExecFile,
    });
    return resolvedBundle;
  } catch (error) {
    await rm(stagingRoot, { recursive: true, force: true }).catch(() => {});
    throw error;
  }
}

async function launchMacUpdate({ executablePath, processId, stagedBundle, updateRoot, version }) {
  const { destination, backup } = await checkMacUpdateTarget({ executablePath, version });
  const helper = path.join(updateRoot, "install-macos-update.sh");
  const helperSource = `#!/bin/sh
set -eu
old_pid="$1"
staged_bundle="$2"
destination="$3"
backup="$4"
attempt=0
while /bin/kill -0 "$old_pid" 2>/dev/null; do
  attempt=$((attempt + 1))
  if [ "$attempt" -gt 240 ]; then exit 2; fi
  /bin/sleep 0.25
done
if [ -e "$backup" ]; then exit 3; fi
/bin/mv "$destination" "$backup"
if /bin/mv "$staged_bundle" "$destination"; then
  /usr/bin/open "$destination"
  exit 0
fi
/bin/mv "$backup" "$destination"
/usr/bin/open "$destination"
exit 4
`;
  await mkdir(updateRoot, { recursive: true, mode: 0o700 });
  await rm(helper, { force: true });
  await writeFile(helper, helperSource, { encoding: "utf8", mode: 0o700 });
  await writeFile(pendingMacUpdatePath(updateRoot), `${JSON.stringify({
    schema_version: "bizhub.desktop-pending-update.v1",
    expected_version: version,
    destination,
    backup,
  }, null, 2)}\n`, { encoding: "utf8", mode: 0o600 });
  const child = spawn("/bin/sh", [helper, String(processId), stagedBundle, destination, backup], {
    detached: true,
    stdio: "ignore",
  });
  child.unref();
}

async function readPendingUpdate(filePath) {
  const metadata = await stat(filePath);
  if (!metadata.isFile() || metadata.size < 2 || metadata.size > MAX_PENDING_BYTES) {
    throw new Error("desktop_update_pending_file_invalid");
  }
  return JSON.parse(await readFile(filePath, "utf8"));
}

async function finalizePendingMacUpdate({ executablePath, currentVersion, updateRoot }) {
  const pendingPath = pendingMacUpdatePath(updateRoot);
  let pending;
  try {
    pending = await readPendingUpdate(pendingPath);
  } catch (error) {
    if (error?.code === "ENOENT") return { status: "none" };
    return { status: "retained" };
  }
  const destination = currentMacBundlePath(executablePath);
  const expectedBackup = `${destination}.bizhub-backup-${currentVersion}`;
  if (
    pending?.schema_version !== "bizhub.desktop-pending-update.v1"
    || pending.expected_version !== currentVersion
    || pending.destination !== destination
    || pending.backup !== expectedBackup
  ) return { status: "retained" };
  // Electron's patched fs treats a real app.asar as a virtual directory. A
  // recursive remove can therefore leave the archive and its parent bundle
  // behind with ENOTEMPTY. original-fs removes the rollback bundle as ordinary
  // files after the exact destination/version checks above have succeeded.
  await rollbackFileSystem().rm(pending.backup, { recursive: true, force: true });
  await rm(pendingPath, { force: true });
  return { status: "finalized" };
}

function windowsPowerShellPath() {
  return path.join(
    process.env.SystemRoot || "C:\\Windows",
    "System32",
    "WindowsPowerShell",
    "v1.0",
    "powershell.exe",
  );
}

const WINDOWS_SIGNATURE_SCRIPT = [
  "$ErrorActionPreference = 'Stop'",
  "function Read-Sig([string]$p) {",
  "  $s = Get-AuthenticodeSignature -LiteralPath $p",
  "  [ordered]@{",
  "    status = [string]$s.Status",
  "    thumbprint = if ($s.SignerCertificate) { ($s.SignerCertificate.Thumbprint -replace '\\s', '').ToUpperInvariant() } else { '' }",
  "    subject = if ($s.SignerCertificate) { [string]$s.SignerCertificate.Subject } else { '' }",
  "  }",
  "}",
  "[ordered]@{",
  "  candidate = Read-Sig $env:BIZHUB_UPDATE_CANDIDATE_PATH",
  "  current = Read-Sig $env:BIZHUB_UPDATE_CURRENT_PATH",
  "} | ConvertTo-Json -Compress",
].join("\n");

async function verifyWindowsUpdateSignature({
  artifactPath,
  executablePath,
  execFileImpl = execFileAsync,
}) {
  if (typeof artifactPath !== "string" || !artifactPath.trim()) {
    throw new Error("desktop_update_windows_artifact_path_invalid");
  }
  if (typeof executablePath !== "string" || !executablePath.trim()) {
    throw new Error("desktop_update_windows_executable_path_invalid");
  }
  const candidatePath = path.resolve(artifactPath);
  const currentPath = path.resolve(executablePath);
  let parsed;
  try {
    const { stdout = "" } = await execFileImpl(
      windowsPowerShellPath(),
      ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", WINDOWS_SIGNATURE_SCRIPT],
      {
        env: {
          ...process.env,
          BIZHUB_UPDATE_CANDIDATE_PATH: candidatePath,
          BIZHUB_UPDATE_CURRENT_PATH: currentPath,
        },
        maxBuffer: 2 * 1024 * 1024,
        windowsHide: true,
      },
    );
    parsed = JSON.parse(String(stdout).trim());
  } catch {
    throw new Error("desktop_update_windows_signature_invalid");
  }
  const candidateStatus = String(parsed?.candidate?.status || "");
  const currentStatus = String(parsed?.current?.status || "");
  const candidateThumbprint = String(parsed?.candidate?.thumbprint || "").replace(/\s+/g, "").toUpperCase();
  const currentThumbprint = String(parsed?.current?.thumbprint || "").replace(/\s+/g, "").toUpperCase();
  const candidateSigned = candidateStatus === "Valid" && /^[0-9A-F]{40}$/.test(candidateThumbprint);
  if (currentStatus === "NotSigned") {
    // An unsigned install has no signer to pin; the update manifest fetched over
    // HTTPS plus the verified SHA-256 is the same trust as the first install.
    // A candidate that carries a broken signature is still refused.
    if (candidateStatus !== "NotSigned" && !candidateSigned) {
      throw new Error("desktop_update_windows_signature_invalid");
    }
  } else {
    if (
      !candidateSigned
      || currentStatus !== "Valid"
      || !/^[0-9A-F]{40}$/.test(currentThumbprint)
    ) {
      throw new Error("desktop_update_windows_signature_invalid");
    }
    if (candidateThumbprint !== currentThumbprint) {
      throw new Error("desktop_update_windows_signer_mismatch");
    }
  }
  return {
    candidate: {
      status: candidateStatus,
      thumbprint: candidateThumbprint,
      subject: String(parsed?.candidate?.subject || ""),
    },
    current: {
      status: currentStatus,
      thumbprint: currentThumbprint,
      subject: String(parsed?.current?.subject || ""),
    },
  };
}

async function prepareWindowsUpdate({ artifactPath, executablePath, execFileImpl = execFileAsync }) {
  await verifyWindowsUpdateSignature({ artifactPath, executablePath, execFileImpl });
  return path.resolve(artifactPath);
}

async function launchWindowsUpdate({
  artifactPath,
  executablePath,
  execFileImpl = execFileAsync,
  spawnImpl = spawn,
}) {
  const verifiedPath = await prepareWindowsUpdate({ artifactPath, executablePath, execFileImpl });
  const child = spawnImpl(verifiedPath, [], {
    detached: true,
    stdio: "ignore",
    windowsHide: false,
  });
  child.unref();
}

module.exports = {
  checkMacUpdateTarget,
  currentMacBundlePath,
  finalizePendingMacUpdate,
  launchMacUpdate,
  launchWindowsUpdate,
  pendingMacUpdatePath,
  prepareMacUpdate,
  prepareWindowsUpdate,
  verifyMacBundleSignature,
  verifyWindowsUpdateSignature,
};
