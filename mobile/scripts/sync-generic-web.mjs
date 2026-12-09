import { buildNeutralShell } from "./build-neutral-shell.mjs";
import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { copyFile, cp, mkdir, mkdtemp, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const MOBILE_ROOT = path.resolve(SCRIPT_DIR, "..");
const REPO_ROOT = path.resolve(MOBILE_ROOT, "..");
const WWW_DIR = path.join(MOBILE_ROOT, "www");
const DESKTOP_ICON = path.join(REPO_ROOT, "desktop", "assets", "icon.png");

function parseArgs(argv) {
  const opts = {
    skipCapSync: false,
  };
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === "--skip-cap-sync") {
      opts.skipCapSync = true;
    } else {
      throw new Error(`unsupported_sync_option:${argv[i]}`);
    }
  }
  return opts;
}

async function syncNativeBrandIcons() {
  if (!existsSync(DESKTOP_ICON)) return;

  // HarmonyOS NEXT icons
  const harmonyIconTargets = [
    path.join(MOBILE_ROOT, "harmonyos-next", "AppScope", "resources", "base", "media", "app_icon.png"),
    path.join(MOBILE_ROOT, "harmonyos-next", "entry", "src", "main", "resources", "base", "media", "app_icon.png"),
  ];
  for (const dest of harmonyIconTargets) {
    await mkdir(path.dirname(dest), { recursive: true });
    await copyFile(DESKTOP_ICON, dest);
  }

  const hasSips = process.platform === "darwin" && existsSync("/usr/bin/sips");

  // iOS 1024x1024 AppIcon (flattened opaque BMP -> PNG via sips so TestFlight never rejects alpha channel)
  const iosIconDest = path.join(
    MOBILE_ROOT,
    "ios",
    "App",
    "App",
    "Assets.xcassets",
    "AppIcon.appiconset",
    "AppIcon-512@2x.png",
  );
  if (existsSync(path.dirname(iosIconDest))) {
    if (hasSips) {
      const tmpDir = await mkdtemp(path.join(os.tmpdir(), "bizhub-icon-"));
      try {
        const bmpPath = path.join(tmpDir, "flat.bmp");
        execFileSync("/usr/bin/sips", ["-s", "format", "bmp", "-z", "1024", "1024", DESKTOP_ICON, "--out", bmpPath], {
          stdio: "ignore",
        });
        execFileSync("/usr/bin/sips", ["-s", "format", "png", bmpPath, "--out", iosIconDest], {
          stdio: "ignore",
        });
      } finally {
        await rm(tmpDir, { recursive: true, force: true });
      }
    } else {
      await copyFile(DESKTOP_ICON, iosIconDest);
    }
  }

  // Android mipmap launcher icons
  const androidRes = path.join(MOBILE_ROOT, "android", "app", "src", "main", "res");
  const mipmapSizes = [
    ["mipmap-mdpi", 48],
    ["mipmap-hdpi", 72],
    ["mipmap-xhdpi", 96],
    ["mipmap-xxhdpi", 144],
    ["mipmap-xxxhdpi", 192],
  ];
  for (const [folder, px] of mipmapSizes) {
    const dir = path.join(androidRes, folder);
    if (!existsSync(dir)) continue;
    for (const fileName of ["ic_launcher.png", "ic_launcher_round.png", "ic_launcher_foreground.png"]) {
      const dest = path.join(dir, fileName);
      if (hasSips) {
        execFileSync("/usr/bin/sips", ["-s", "format", "png", "-z", String(px), String(px), DESKTOP_ICON, "--out", dest], {
          stdio: "ignore",
        });
      } else {
        await copyFile(DESKTOP_ICON, dest);
      }
    }
  }
}

async function syncHarmonyRawfileWww() {
  const harmonyWww = path.join(
    MOBILE_ROOT,
    "harmonyos-next",
    "entry",
    "src",
    "main",
    "resources",
    "rawfile",
    "www",
  );
  await rm(harmonyWww, { recursive: true, force: true });
  await mkdir(path.dirname(harmonyWww), { recursive: true });
  await cp(WWW_DIR, harmonyWww, { recursive: true });
  return harmonyWww;
}

export async function syncGenericWeb(options = {}) {
  const shellResult = await buildNeutralShell();
  await syncNativeBrandIcons();

  if (!options.skipCapSync) {
    const npxBin = process.platform === "win32" ? "npx.cmd" : "npx";
    execFileSync(npxBin, ["cap", "sync"], {
      cwd: MOBILE_ROOT,
      stdio: "inherit",
    });
  }

  const harmonyWww = await syncHarmonyRawfileWww();
  return {
    status: "ok",
    wwwDir: shellResult.wwwDir,
    harmonyWwwDir: harmonyWww,
    shellFiles: shellResult.shellFiles,
  };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const opts = parseArgs(process.argv.slice(2));
  const summary = await syncGenericWeb(opts);
  process.stdout.write(`${JSON.stringify(summary)}\n`);
}
