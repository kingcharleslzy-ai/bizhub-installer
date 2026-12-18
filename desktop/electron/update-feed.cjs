// 下载、校验、安装全交给 electron-updater；这里只回答“去哪个地址拿 latest.yml”。
// 本仓同时发服务端、手机端等多种产品，electron-updater 自带的 GitHub 来源不能按标签前缀筛，
// 所以先按 `desktop-v` 前缀在发布列表里挑出最新一个带更新清单的桌面版，再交给通用（generic）来源。

const CHANNEL_SCHEMA = "bizhub.desktop-update-channel.v2";

function fail(code) {
  throw new Error(code);
}

function httpsBaseUrl(value, code) {
  let parsed;
  try {
    parsed = new URL(String(value));
  } catch {
    fail(code);
  }
  if (parsed.protocol !== "https:" || parsed.username || parsed.password || parsed.search || parsed.hash) fail(code);
  return parsed.toString().replace(/\/?$/, "/");
}

function normalizeUpdateConfig(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) fail("desktop_update_config_invalid");
  if (value.schema_version !== CHANNEL_SCHEMA) fail("desktop_update_config_schema_invalid");
  if (typeof value.enabled !== "boolean" || typeof value.auto_download !== "boolean") {
    fail("desktop_update_config_flags_invalid");
  }
  const checkIntervalHours = Number(value.check_interval_hours);
  if (!Number.isInteger(checkIntervalHours) || checkIntervalHours < 1 || checkIntervalHours > 168) {
    fail("desktop_update_check_interval_invalid");
  }
  const repository = String(value.repository || "");
  if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repository)) fail("desktop_update_repository_invalid");
  const tagPrefix = String(value.tag_prefix || "");
  if (!/^desktop-v[0-9A-Za-z._-]*$/.test(tagPrefix)) fail("desktop_update_tag_prefix_invalid");
  return {
    enabled: value.enabled,
    autoDownload: value.auto_download,
    checkIntervalHours,
    includePrerelease: value.include_prerelease === true,
    repository,
    tagPrefix,
    mirrorUrl: value.mirror_url ? httpsBaseUrl(value.mirror_url, "desktop_update_mirror_url_invalid") : "",
  };
}

function updateMetadataName(platform) {
  if (platform === "darwin") return "latest-mac.yml";
  if (platform === "win32") return "latest.yml";
  return fail("desktop_update_platform_unsupported");
}

// GitHub 发布列表按创建时间倒序；取第一个符合条件的桌面版，版本比较交给 electron-updater。
function selectFeedRelease(releases, config, platform) {
  if (!Array.isArray(releases)) fail("desktop_update_release_list_invalid");
  const metadata = updateMetadataName(platform);
  const release = releases.find((candidate) => (
    candidate
    && candidate.draft !== true
    && (config.includePrerelease || candidate.prerelease !== true)
    && String(candidate.tag_name || "").startsWith(config.tagPrefix)
    && Array.isArray(candidate.assets)
    && candidate.assets.some((asset) => asset?.name === metadata)
  ));
  if (!release) return null;
  return `https://github.com/${config.repository}/releases/download/${encodeURIComponent(release.tag_name)}/`;
}

async function resolveGithubFeedUrl({ fetchImpl, config, platform }) {
  const response = await fetchImpl(`https://api.github.com/repos/${config.repository}/releases?per_page=50`, {
    headers: { Accept: "application/vnd.github+json", "User-Agent": "BizHub-Desktop-Updater" },
    signal: AbortSignal.timeout(15_000),
  });
  if (!response.ok) fail(`desktop_update_http_${response.status}`);
  return selectFeedRelease(await response.json(), config, platform);
}

module.exports = {
  normalizeUpdateConfig,
  resolveGithubFeedUrl,
  selectFeedRelease,
};
