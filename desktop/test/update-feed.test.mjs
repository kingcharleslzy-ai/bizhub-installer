import assert from "node:assert/strict";
import { createRequire } from "node:module";
import test from "node:test";

const require = createRequire(import.meta.url);
const { normalizeUpdateConfig, resolveGithubFeedUrl, selectFeedRelease } = require("../electron/update-feed.cjs");

const CONFIG = normalizeUpdateConfig({
  schema_version: "bizhub.desktop-update-channel.v2",
  enabled: true,
  auto_download: true,
  check_interval_hours: 24,
  include_prerelease: true,
  repository: "example/bizhub",
  tag_prefix: "desktop-v",
  mirror_url: "https://updates.example.com/desktop",
});

function release(tag, assets, extra = {}) {
  return { tag_name: tag, draft: false, prerelease: true, assets: assets.map((name) => ({ name })), ...extra };
}

test("normalizes the update channel and rejects unsafe values", () => {
  assert.equal(CONFIG.mirrorUrl, "https://updates.example.com/desktop/");
  assert.equal(CONFIG.checkIntervalHours, 24);
  for (const [patch, code] of [
    [{ schema_version: "bizhub.desktop-update-channel.v1" }, "desktop_update_config_schema_invalid"],
    [{ repository: "example" }, "desktop_update_repository_invalid"],
    [{ tag_prefix: "v" }, "desktop_update_tag_prefix_invalid"],
    [{ mirror_url: "http://updates.example.com/" }, "desktop_update_mirror_url_invalid"],
    [{ check_interval_hours: 0 }, "desktop_update_check_interval_invalid"],
  ]) {
    assert.throws(() => normalizeUpdateConfig({
      schema_version: "bizhub.desktop-update-channel.v2",
      enabled: true,
      auto_download: true,
      check_interval_hours: 24,
      repository: "example/bizhub",
      tag_prefix: "desktop-v",
      ...patch,
    }), new RegExp(code));
  }
});

test("picks the newest Desktop release that carries electron-updater metadata", () => {
  const releases = [
    release("android-v0.1.6", ["latest.yml"]),
    release("desktop-v0.1.40-internal.3", ["latest.yml"], { draft: true }),
    release("desktop-v0.1.39-internal.2", ["latest-mac.yml"]),
    release("desktop-v0.1.38-internal.1", ["latest.yml", "latest-mac.yml"]),
    release("desktop-v0.1.37-internal.50", ["desktop-update.json"]),
  ];
  assert.equal(
    selectFeedRelease(releases, CONFIG, "win32"),
    "https://github.com/example/bizhub/releases/download/desktop-v0.1.38-internal.1/",
  );
  assert.equal(
    selectFeedRelease(releases, CONFIG, "darwin"),
    "https://github.com/example/bizhub/releases/download/desktop-v0.1.39-internal.2/",
  );
  assert.equal(selectFeedRelease(releases, { ...CONFIG, includePrerelease: false }, "win32"), null);
  assert.equal(selectFeedRelease(releases.slice(4), CONFIG, "win32"), null);
  assert.throws(() => selectFeedRelease(releases, CONFIG, "linux"), /desktop_update_platform_unsupported/);
});

test("reads the GitHub release list and fails on HTTP errors", async () => {
  const requested = [];
  const feed = await resolveGithubFeedUrl({
    config: CONFIG,
    platform: "win32",
    fetchImpl: async (url) => {
      requested.push(url);
      return { ok: true, json: async () => [release("desktop-v0.1.38", ["latest.yml"])] };
    },
  });
  assert.deepEqual(requested, ["https://api.github.com/repos/example/bizhub/releases?per_page=50"]);
  assert.equal(feed, "https://github.com/example/bizhub/releases/download/desktop-v0.1.38/");
  await assert.rejects(
    resolveGithubFeedUrl({ config: CONFIG, platform: "win32", fetchImpl: async () => ({ ok: false, status: 403 }) }),
    /desktop_update_http_403/,
  );
});
