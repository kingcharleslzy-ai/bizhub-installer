import { copyFile, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const MOBILE_ROOT = path.resolve(SCRIPT_DIR, "..");
const REPO_ROOT = path.resolve(MOBILE_ROOT, "..");
const SRC_DIR = path.join(MOBILE_ROOT, "src");
const WWW_DIR = path.join(MOBILE_ROOT, "www");

export async function buildNeutralShell() {
  // Preserve www/app if an external generic frontend bundle was previously synced, rebuild shell root cleanly
  await mkdir(WWW_DIR, { recursive: true });
  await mkdir(path.join(WWW_DIR, "config"), { recursive: true });
  await mkdir(path.join(WWW_DIR, "vendor"), { recursive: true });

  const shellFiles = [
    "index.html",
    "styles.css",
    "shell-app.js",
    "native-bridge.js",
    "workspace-discovery.js",
    "voice-ring-buffer.js",
    "demo-data.js",
  ];

  for (const name of shellFiles) {
    await copyFile(path.join(SRC_DIR, name), path.join(WWW_DIR, name));
  }

  // Reuse desktop BosMark 532 green icon and neutral account directory / Ed25519 trust store
  await copyFile(
    path.join(REPO_ROOT, "desktop", "assets", "icon.png"),
    path.join(WWW_DIR, "icon.png"),
  );
  await copyFile(
    path.join(MOBILE_ROOT, "config", "account-directory.json"),
    path.join(WWW_DIR, "config", "account-directory.json"),
  );
  await copyFile(
    path.join(MOBILE_ROOT, "config", "trusted-connection-keys.json"),
    path.join(WWW_DIR, "config", "trusted-connection-keys.json"),
  );

  // Copy audited zero-dependency @noble/ed25519 ESM fallback for WebViews without WebCrypto Ed25519
  const noblePath = path.join(MOBILE_ROOT, "node_modules", "@noble", "ed25519", "index.js");
  await copyFile(noblePath, path.join(WWW_DIR, "vendor", "noble-ed25519.js"));

  // Emit standalone early-boot bridge injector script for synced generic frontend pages (/app/index.html)
  const bootInjector = `import { installBizHubNativeBridge } from "../native-bridge.js";
installBizHubNativeBridge(window, {
  appVersion: "0.1.0",
  onWorkspaceSwitched: () => {
    window.location.replace("../index.html");
  },
});
`;
  await writeFile(path.join(WWW_DIR, "bridge-autoload.js"), bootInjector, "utf8");

  const trustRaw = await readFile(path.join(WWW_DIR, "config", "trusted-connection-keys.json"), "utf8");
  const trustJson = JSON.parse(trustRaw);
  return {
    wwwDir: WWW_DIR,
    shellFiles: shellFiles.length,
    trustedKeys: trustJson.keys?.length ?? 0,
  };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const result = await buildNeutralShell();
  process.stdout.write(`${JSON.stringify({ status: "ok", ...result })}\n`);
}
