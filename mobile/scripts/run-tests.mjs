import { spawnSync } from "node:child_process";
import { readdir } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const MOBILE_ROOT = path.resolve(SCRIPT_DIR, "..");
const TEST_DIR = path.join(MOBILE_ROOT, "test");

export function runMobileUnitTests() {
  return readdir(TEST_DIR).then((entries) => {
    const testFiles = entries
      .filter((name) => name.endsWith(".test.mjs"))
      .sort()
      .map((name) => path.join(TEST_DIR, name));

    if (testFiles.length === 0) {
      throw new Error("no_mobile_unit_tests_found");
    }

    const result = spawnSync(process.execPath, ["--test", ...testFiles], {
      cwd: MOBILE_ROOT,
      stdio: "inherit",
    });

    if (result.status !== 0) {
      process.exit(result.status ?? 1);
    }
    return { testFiles: testFiles.length };
  });
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  await runMobileUnitTests();
}
