import { containsPrivateMarker } from "../../desktop/test/support/private-markers.mjs";
import { buildNeutralShell } from "./build-neutral-shell.mjs";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync } from "node:fs";
import { copyFile, cp, mkdir, mkdtemp, readdir, readFile, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const MOBILE_ROOT = path.resolve(SCRIPT_DIR, "..");
const REPO_ROOT = path.resolve(MOBILE_ROOT, "..");
const WWW_DIR = path.join(MOBILE_ROOT, "www");
const DESKTOP_ICON = path.join(REPO_ROOT, "desktop", "assets", "icon.png");

const EXTRA_HASH_MARKERS = [
  { id: "extraTerm1", prefixCodePoint: 32511, length: 2, sha256: "9d95ed4b6678a3533b06ca927e7e19b8142c7d5003609dc2645cb42f4085ff8a" },
  { id: "extraTerm2", prefixCodePoint: 28023, length: 2, sha256: "77d73658c5ef6239a4b934e2b5f7ff07abfbc1a5499cb71ec8bb7624478b7f31" },
  { id: "extraTerm3", prefixCodePoint: 26230, length: 2, sha256: "c16229837ee87e74670163ee9ac276da19c9bb8e3012c2d8d6f8280420926a07" },
  { id: "extraTerm4", prefixCodePoint: 38082, length: 2, sha256: "e838fd6c7a021b145de9606bc9eace3b5cd036602151e49f6232b3aad79d7822" },
];

const STANDARD_MARKER_KEYS = [
  "profile",
  "site",
  "domain",
  "nameA",
  "nameB",
  "materialA",
  "materialB",
  "provider",
  "repository",
];

const TEXT_EXTS = new Set([".html", ".js", ".mjs", ".cjs", ".css", ".json", ".svg", ".txt", ".map"]);

function containsExtraMarker(text, marker) {
  const folded = text.toLowerCase();
  const prefix = String.fromCodePoint(marker.prefixCodePoint);
  for (let at = folded.indexOf(prefix); at !== -1; at = folded.indexOf(prefix, at + 1)) {
    const candidate = folded.slice(at, at + marker.length);
    if (createHash("sha256").update(candidate).digest("hex") === marker.sha256) {
      return true;
    }
  }
  return false;
}

async function collectFiles(dir) {
  const out = [];
  if (!existsSync(dir)) return out;
  for (const entry of await readdir(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) out.push(...await collectFiles(full));
    else if (entry.isFile()) out.push(full);
  }
  return out;
}

async function assertCleanGenericBundle(bundleDir) {
  const files = await collectFiles(bundleDir);
  const violations = [];
  for (const file of files) {
    if (!TEXT_EXTS.has(path.extname(file).toLowerCase())) continue;
    const content = await readFile(file, "utf8");
    for (const key of STANDARD_MARKER_KEYS) {
      if (containsPrivateMarker(content, key)) {
        violations.push(`${path.relative(bundleDir, file)}:${key}`);
      }
    }
    for (const extra of EXTRA_HASH_MARKERS) {
      if (containsExtraMarker(content, extra)) {
        violations.push(`${path.relative(bundleDir, file)}:${extra.id}`);
      }
    }
  }
  if (violations.length > 0) {
    throw new Error(`generic_frontend_private_marker_detected:${violations.join(",")}`);
  }
}

function parseArgs(argv) {
  const opts = {
    frontendDir: process.env.BIZHUB_FRONTEND_DIR || "",
    skipCapSync: false,
  };
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === "--frontend-dir" && argv[i + 1]) {
      opts.frontendDir = path.resolve(argv[i + 1]);
      i += 1;
    } else if (argv[i] === "--skip-cap-sync") {
      opts.skipCapSync = true;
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

async function buildAndEmbedExternalGenericFrontend(frontendDir) {
  if (!existsSync(path.join(frontendDir, "package.json"))) {
    throw new Error(`frontend_dir_invalid:${frontendDir}`);
  }
  const tempBuildRoot = await mkdtemp(path.join(os.tmpdir(), "bizhub-generic-mobile-"));
  try {
    execFileSync("npm", ["run", "build"], {
      cwd: frontendDir,
      stdio: "inherit",
      env: {
        ...process.env,
        BIZHUB_DESKTOP_PROFILE: "generic",
        BIZHUB_TEST_ROOT: tempBuildRoot,
      },
    });
    const builtDist = existsSync(path.join(tempBuildRoot, "frontend-dist"))
      ? path.join(tempBuildRoot, "frontend-dist")
      : path.join(frontendDir, "dist");

    await assertCleanGenericBundle(builtDist);

    const targetAppDir = path.join(WWW_DIR, "app");
    await rm(targetAppDir, { recursive: true, force: true });
    await cp(builtDist, targetAppDir, { recursive: true });

    const appIndexPath = path.join(targetAppDir, "index.html");
    if (existsSync(appIndexPath)) {
      let html = await readFile(appIndexPath, "utf8");
      const injectorTag = '<script type="module" src="../bridge-autoload.js"></script>';
      if (!html.includes("bridge-autoload.js")) {
        html = html.replace("<head>", `<head>\n  ${injectorTag}`);
        await writeFile(appIndexPath, html, "utf8");
      }
    }
  } finally {
    await rm(tempBuildRoot, { recursive: true, force: true });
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
  if (options.frontendDir) {
    await buildAndEmbedExternalGenericFrontend(options.frontendDir);
  }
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
    embeddedGenericFrontend: Boolean(options.frontendDir),
  };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const opts = parseArgs(process.argv.slice(2));
  const summary = await syncGenericWeb(opts);
  process.stdout.write(`${JSON.stringify(summary)}\n`);
}
