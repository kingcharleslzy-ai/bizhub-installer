#!/usr/bin/env bash
# 发一版安卓内测包到更新通道：从已合进 main 的干净检出打 release 包，
# 连同 android-update.json 发成本仓的 android-v<版本> 预发布，已装的 App 打开时会提示更新。
# 版本号只改 mobile/package.json；同一版本号不能发两次（App 按 versionCode 比新旧）。
# 签名：设了 BIZHUB_ANDROID_KEYSTORE_* 就用正式内测钥匙，否则用本机调试钥匙——
# 新包签名必须和手机上已装的一致，换钥匙等于大家都要卸载重装一次。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MOBILE_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
REPO_ROOT="$(cd "${MOBILE_ROOT}/.." && pwd)"
NOTES="${1:-}"

cd "${REPO_ROOT}"
if [[ -n "$(git status --porcelain)" ]]; then
  echo "工作区有未提交改动，只从干净检出发版。" >&2
  exit 1
fi
git fetch -q origin main
if [[ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main)" ]]; then
  echo "当前检出不是 origin/main 最新提交，只发已合进 main 的版本。" >&2
  exit 1
fi

VERSION="$(node -p "require('${MOBILE_ROOT}/package.json').version")"
TAG="android-v${VERSION}"
if gh release view "${TAG}" >/dev/null 2>&1; then
  echo "${TAG} 已经发过，先在 mobile/package.json 升版本号。" >&2
  exit 1
fi

node "${SCRIPT_DIR}/build-neutral-shell.mjs"
bash "${SCRIPT_DIR}/build-android-internal-apk.sh"

OUT_DIR="${MOBILE_ROOT}/out/android-release"
rm -rf "${OUT_DIR}" && mkdir -p "${OUT_DIR}"
APK="${OUT_DIR}/bizhub-bos-android-${VERSION}.apk"
cp "${MOBILE_ROOT}/out/bizhub-bos-mobile-release.apk" "${APK}"
node "${SCRIPT_DIR}/make-android-update-manifest.mjs" "${APK}" "${OUT_DIR}/android-update.json" "${VERSION}" "${NOTES}"

gh release create "${TAG}" "${APK}" "${OUT_DIR}/android-update.json" \
  --target "$(git rev-parse HEAD)" \
  --prerelease \
  --title "BizHub BOS Android ${VERSION} Internal" \
  --notes "${NOTES:-安卓内测包 ${VERSION}}"

echo "已发布 ${TAG}；已装的 App 回到前台时会提示更新（6 小时内只查一次）。"
