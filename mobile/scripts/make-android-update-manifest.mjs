// 生成安卓自带检查更新读的 android-update.json（口径照搬桌面版 desktop-update.json）：
// 版本号、安装包文件名、字节数、SHA-256 都从这一份来，App 只信 Release 附带的这份清单。
import { createHash } from "node:crypto";
import { readFile, stat, writeFile } from "node:fs/promises";
import path from "node:path";

const [, , apkPath, outPath, version, ...notesParts] = process.argv;
if (!apkPath || !outPath || !/^\d+\.\d+\.\d+$/.test(version || "")) {
  console.error("用法: node make-android-update-manifest.mjs <apk> <输出 json> <版本 x.y.z> [更新说明]");
  process.exit(2);
}
const [major, minor, patch] = version.split(".").map(Number);
if (minor > 99 || patch > 99) {
  console.error("次版本号和修订号不能超过 99（versionCode = 主*10000 + 次*100 + 修订）");
  process.exit(2);
}
const notes = notesParts.join(" ").slice(0, 400);
const meta = await stat(apkPath);
if (!meta.isFile() || meta.size < 1) {
  console.error("安装包不存在或为空");
  process.exit(2);
}
const name = path.basename(apkPath);
if (!name.endsWith(".apk")) {
  console.error("安装包文件名须以 .apk 结尾");
  process.exit(2);
}
const manifest = {
  schema_version: "bizhub.android-update.v1",
  version_name: version,
  version_code: major * 10000 + minor * 100 + patch,
  published_at: new Date().toISOString(),
  release_notes: notes,
  apk: {
    name,
    bytes: meta.size,
    sha256: createHash("sha256").update(await readFile(apkPath)).digest("hex"),
  },
};
await writeFile(outPath, `${JSON.stringify(manifest, null, 2)}\n`);
console.log(JSON.stringify(manifest));
