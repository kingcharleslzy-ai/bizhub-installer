import assert from "node:assert/strict";
import { createRequire } from "node:module";
import test from "node:test";

const require = createRequire(import.meta.url);
const {
  SQUIRREL_HOOK_TIMEOUT_MS,
  handleSquirrelStartup,
  squirrelAction,
  squirrelLoginItem,
} = require("../electron/squirrel-startup.cjs");

test("ignores non-Windows and ordinary Windows launches", () => {
  assert.equal(squirrelAction(["electron"], "/Applications/BizHub Desktop", "darwin"), null);
  assert.equal(squirrelAction(["BizHub Desktop.exe"], "C:\\app\\BizHub Desktop.exe", "win32"), null);
});

test("maps Squirrel install and uninstall events to bounded shortcut commands", () => {
  assert.deepEqual(
    squirrelAction(
      ["BizHub Desktop.exe", "--squirrel-install"],
      "C:\\Users\\test\\AppData\\Local\\bizhub_desktop\\app-0.1.0\\BizHub Desktop.exe",
      "win32",
    ),
    {
      event: "--squirrel-install",
      command: "C:\\Users\\test\\AppData\\Local\\bizhub_desktop\\Update.exe",
      args: ["--createShortcut", "BizHub Desktop.exe"],
    },
  );
  assert.deepEqual(
    squirrelAction(
      ["BizHub Desktop.exe", "--squirrel-uninstall"],
      "C:\\Users\\test\\AppData\\Local\\bizhub_desktop\\app-0.1.0\\BizHub Desktop.exe",
      "win32",
    )?.args,
    ["--removeShortcut", "BizHub Desktop.exe"],
  );
});

test("handles a Squirrel event without entering the normal Desktop lifecycle", () => {
  const launches = [];
  const listeners = {};
  const loginItems = [];
  let quitCount = 0;
  let timeoutCallback = null;
  const handled = handleSquirrelStartup(
    {
      quit: () => { quitCount += 1; },
      setLoginItemSettings: (settings) => { loginItems.push(settings); },
    },
    {
      argv: ["BizHub Desktop.exe", "--squirrel-uninstall"],
      execPath: "C:\\Local\\bizhub_desktop\\app-0.1.0\\BizHub Desktop.exe",
      platform: "win32",
      exists: () => true,
      spawn: (command, args, options) => {
        launches.push({ command, args, options });
        return { once: (event, callback) => { listeners[event] = callback; }, unref: () => {} };
      },
      setTimeout: (callback, delay) => {
        assert.equal(delay, SQUIRREL_HOOK_TIMEOUT_MS);
        timeoutCallback = callback;
      },
    },
  );
  assert.equal(handled, true);
  assert.equal(launches.length, 1);
  assert.deepEqual(loginItems, [{
    openAtLogin: false,
    path: "C:\\Local\\bizhub_desktop\\Update.exe",
    args: ["--processStart", '"BizHub Desktop.exe"'],
  }]);
  // Squirrel removes the install folder once this hook exits, so quit only
  // after Update.exe has finished removing the shortcuts.
  assert.equal(quitCount, 0);
  listeners.exit();
  timeoutCallback();
  assert.equal(quitCount, 1);
});

test("points the Windows login item at Squirrel's Update.exe only when it exists", () => {
  const execPath = "C:\\Local\\bizhub_desktop\\app-0.1.0\\BizHub Desktop.exe";
  assert.deepEqual(squirrelLoginItem(execPath, "win32", () => true), {
    path: "C:\\Local\\bizhub_desktop\\Update.exe",
    args: ["--processStart", '"BizHub Desktop.exe"'],
  });
  assert.equal(squirrelLoginItem(execPath, "win32", () => false), null);
  assert.equal(squirrelLoginItem("/Applications/BizHub Desktop", "darwin", () => true), null);
});
