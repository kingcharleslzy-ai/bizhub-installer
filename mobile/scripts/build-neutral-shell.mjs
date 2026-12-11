import { copyFile, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const MOBILE_ROOT = path.resolve(SCRIPT_DIR, "..");
const REPO_ROOT = path.resolve(MOBILE_ROOT, "..");
const SRC_DIR = path.join(MOBILE_ROOT, "src");
const WWW_DIR = path.join(MOBILE_ROOT, "www");

export async function buildNeutralShell() {
  const pkg = JSON.parse(await readFile(path.join(MOBILE_ROOT, "package.json"), "utf8"));
  const appVersion = String(pkg.version || "").trim();
  if (!/^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$/.test(appVersion)) {
    throw new Error(`invalid_mobile_package_version:${appVersion}`);
  }

  // Keep www/ purely as the lightweight customer-neutral cloud guide shell.
  // Never embed cross-origin remote business frontend copies under www/app/.
  await rm(path.join(WWW_DIR, "app"), { recursive: true, force: true });
  await rm(path.join(WWW_DIR, "bridge-autoload.js"), { force: true });
  await rm(path.join(WWW_DIR, "demo-data.js"), { force: true });

  await mkdir(WWW_DIR, { recursive: true });
  await mkdir(path.join(WWW_DIR, "config"), { recursive: true });
  await mkdir(path.join(WWW_DIR, "vendor"), { recursive: true });

  const shellFiles = [
    "index.html",
    "styles.css",
    "shell-app.js",
    "native-bridge.js",
    "workspace-discovery.js",
    "workspace-session.js",
    "hold-to-talk.js",
    "voice-ring-buffer.js",
    "qr-camera.js",
  ];

  for (const name of shellFiles) {
    if (name === "shell-app.js") {
      const raw = await readFile(path.join(SRC_DIR, name), "utf8");
      const injected = raw.replace(
        /^const APP_VERSION = "[^"]*";$/m,
        `const APP_VERSION = ${JSON.stringify(appVersion)};`,
      );
      if (injected === raw && !raw.includes(`const APP_VERSION = ${JSON.stringify(appVersion)};`)) {
        throw new Error("shell_app_version_placeholder_missing");
      }
      await writeFile(path.join(WWW_DIR, name), injected, "utf8");
    } else {
      await copyFile(path.join(SRC_DIR, name), path.join(WWW_DIR, name));
    }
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

  // 引导页相机扫码认码用 jsQR（Apache-2.0）的浏览器包，页面里一个 <script> 引入，挂在 window.jsQR
  const jsqrPath = path.join(MOBILE_ROOT, "node_modules", "jsqr", "dist", "jsQR.js");
  await copyFile(jsqrPath, path.join(WWW_DIR, "vendor", "jsqr.js"));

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
