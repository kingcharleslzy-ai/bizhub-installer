const { spawn } = require("node:child_process");
const { existsSync } = require("node:fs");
const path = require("node:path");

const SQUIRREL_EVENTS = new Set([
  "--squirrel-install",
  "--squirrel-updated",
  "--squirrel-uninstall",
  "--squirrel-obsolete",
]);
// Squirrel waits 10-15 seconds for a hook; finish before it gives up.
const SQUIRREL_HOOK_TIMEOUT_MS = 8_000;

function squirrelUpdateExecutable(execPath) {
  return path.win32.resolve(path.win32.dirname(execPath), "..", "Update.exe");
}

function squirrelAction(argv, execPath, platform = process.platform) {
  if (platform !== "win32") return null;
  const event = argv[1];
  if (!SQUIRREL_EVENTS.has(event)) return null;
  if (event === "--squirrel-obsolete") return { event, command: null, args: [] };
  const executableName = path.win32.basename(execPath);
  return {
    event,
    command: squirrelUpdateExecutable(execPath),
    args: [
      event === "--squirrel-uninstall" ? "--removeShortcut" : "--createShortcut",
      executableName,
    ],
  };
}

// Electron's Squirrel guidance: a login item must launch through Squirrel's
// root launcher so it keeps working after updates move the app-x.y.z folder.
function squirrelLoginItem(execPath, platform = process.platform, exists = existsSync) {
  if (platform !== "win32") return null;
  const updateExecutable = squirrelUpdateExecutable(execPath);
  if (!exists(updateExecutable)) return null;
  return {
    path: updateExecutable,
    args: ["--processStart", `"${path.win32.basename(execPath)}"`],
  };
}

function handleSquirrelStartup(app, options = {}) {
  const argv = options.argv || process.argv;
  const execPath = options.execPath || process.execPath;
  const platform = options.platform || process.platform;
  const launch = options.spawn || spawn;
  const defer = options.setTimeout || setTimeout;
  const action = squirrelAction(argv, execPath, platform);
  if (!action) return false;
  if (action.event === "--squirrel-uninstall") {
    try {
      app.setLoginItemSettings?.({
        openAtLogin: false,
        ...(squirrelLoginItem(execPath, platform, options.exists) || {}),
      });
    } catch {}
  }
  let finished = false;
  const finish = () => {
    if (finished) return;
    finished = true;
    app.quit();
  };
  if (action.command) {
    // Wait for Update.exe to finish the shortcut work: Squirrel deletes the
    // install folder as soon as this hook exits.
    const child = launch(action.command, action.args, { detached: true, stdio: "ignore" });
    child.once("error", finish);
    child.once("exit", finish);
    child.unref();
    defer(finish, SQUIRREL_HOOK_TIMEOUT_MS);
  } else {
    defer(finish, 0);
  }
  return true;
}

module.exports = { SQUIRREL_HOOK_TIMEOUT_MS, handleSquirrelStartup, squirrelAction, squirrelLoginItem };
