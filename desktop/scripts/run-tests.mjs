// Respect the host scheduler grant; other hosts retain Node's default concurrency.
import { homedir } from "node:os";
import { existsSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { spawnSync } from "node:child_process";
const inheritedStdio = ["inherit", "inherit", "inherit"];
for (const value of (process.env.CI_SLOT_LEASE_FDS || "").split(",").filter(Boolean)) {
  const fd = Number(value);
  if (!Number.isSafeInteger(fd) || fd < 3 || fd > 1024) throw new Error("Invalid CI_SLOT_LEASE_FDS");
  while (inheritedStdio.length <= fd) inheritedStdio.push("ignore");
  inheritedStdio[fd] = fd;
}

const inside = process.argv[2] === "--ci-slot-child";
const extraArgs = process.argv.slice(inside ? 3 : 2);
const scheduler = join(homedir(), ".local", "bin", "ci-slot");
if (process.platform === "darwin" && existsSync(scheduler) && !inside) {
  const result = spawnSync(scheduler, ["--test-workers", "4", "--test-min-workers", "1", "--", process.execPath, process.argv[1], "--ci-slot-child", ...extraArgs], { stdio: inheritedStdio });
  if (result.error) throw result.error;
  if (result.signal) process.kill(process.pid, result.signal);
  else process.exit(result.status ?? 1);
}
const grant = process.env.CI_SLOT_WORKERS;
if (grant && !/^[1-9][0-9]*$/.test(grant)) throw new Error("Invalid CI_SLOT_WORKERS");
const args = ["--test", ...(grant ? [`--test-concurrency=${grant}`] : []), ...extraArgs, ...readdirSync("test").filter(name => name.endsWith(".test.mjs")).sort().map(name => `test/${name}`)];
const result = spawnSync(process.execPath, args, { stdio: "inherit" });
if (result.error) throw result.error;
if (result.signal) process.kill(process.pid, result.signal);
else process.exit(result.status ?? 1);
