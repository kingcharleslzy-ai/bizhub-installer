#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MOBILE_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
TEAM_ID="${BIZHUB_APPLE_TEAM_ID:-7N52BW6UTQ}"
UPLOAD_TESTFLIGHT=0
FRONTEND_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --upload-testflight)
      UPLOAD_TESTFLIGHT=1
      shift
      ;;
    --frontend-dir)
      FRONTEND_ARGS=(--frontend-dir "$2")
      shift 2
      ;;
    *)
      echo "未知参数: $1 (支持 --upload-testflight, --frontend-dir <path>)" >&2
      exit 2
      ;;
  esac
done

if [[ -z "${DEVELOPER_DIR:-}" && -d "/Applications/Xcode.app/Contents/Developer" ]]; then
  export DEVELOPER_DIR="/Applications/Xcode.app/Contents/Developer"
fi

if ! xcodebuild -version >/dev/null 2>&1; then
  echo "未检测到完整 Xcode.app（当前仅安装 CommandLineTools）。" >&2
  echo "请确保 /Applications/Xcode.app 已就位，或设置 DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer。" >&2
  exit 1
fi

echo "[1/4] 同步纯净通用前端包并更新 Capacitor iOS 工程..."
if [[ ${#FRONTEND_ARGS[@]} -gt 0 ]]; then
  node "${SCRIPT_DIR}/sync-generic-web.mjs" "${FRONTEND_ARGS[@]}"
else
  node "${SCRIPT_DIR}/sync-generic-web.mjs"
fi

echo "[2/4] 执行公开仓库边界与零私有词门禁校验..."
node "${SCRIPT_DIR}/verify-mobile-boundary.mjs"

AUTH_ARGS=()
if [[ -n "${BIZHUB_APPLE_API_KEY_FILE:-}" && -n "${BIZHUB_APPLE_API_KEY_ID:-}" && -n "${BIZHUB_APPLE_API_ISSUER:-}" ]]; then
  AUTH_ARGS=(
    -authenticationKeyPath "${BIZHUB_APPLE_API_KEY_FILE}"
    -authenticationKeyID "${BIZHUB_APPLE_API_KEY_ID}"
    -authenticationKeyIssuerID "${BIZHUB_APPLE_API_ISSUER}"
  )
fi

ARCHIVE_PATH="${MOBILE_ROOT}/out/BizHubBOS.xcarchive"
EXPORT_DIR="${MOBILE_ROOT}/out/ipa"
rm -rf "${ARCHIVE_PATH}" "${EXPORT_DIR}"
mkdir -p "${MOBILE_ROOT}/out"

echo "[3/4] 调用 xcodebuild archive 归档签名工程 (Team ${TEAM_ID})..."
if [[ ${#AUTH_ARGS[@]} -gt 0 ]]; then
  xcodebuild \
    -project "${MOBILE_ROOT}/ios/App/App.xcodeproj" \
    -scheme App \
    -configuration Release \
    -destination "generic/platform=iOS" \
    -archivePath "${ARCHIVE_PATH}" \
    DEVELOPMENT_TEAM="${TEAM_ID}" \
    -allowProvisioningUpdates \
    "${AUTH_ARGS[@]}" \
    archive
else
  xcodebuild \
    -project "${MOBILE_ROOT}/ios/App/App.xcodeproj" \
    -scheme App \
    -configuration Release \
    -destination "generic/platform=iOS" \
    -archivePath "${ARCHIVE_PATH}" \
    DEVELOPMENT_TEAM="${TEAM_ID}" \
    -allowProvisioningUpdates \
    archive
fi

EXPORT_PLIST="${MOBILE_ROOT}/ios/ExportOptions-TestFlight.plist"
if [[ "${UPLOAD_TESTFLIGHT}" -eq 1 ]]; then
  EXPORT_PLIST="${MOBILE_ROOT}/out/ExportOptions-Upload.plist"
  sed 's|<string>export</string>|<string>upload</string>|' \
    "${MOBILE_ROOT}/ios/ExportOptions-TestFlight.plist" > "${EXPORT_PLIST}"
fi

echo "[4/4] 导出 TestFlight IPA 内测安装包..."
if [[ ${#AUTH_ARGS[@]} -gt 0 ]]; then
  xcodebuild \
    -exportArchive \
    -archivePath "${ARCHIVE_PATH}" \
    -exportOptionsPlist "${EXPORT_PLIST}" \
    -exportPath "${EXPORT_DIR}" \
    -allowProvisioningUpdates \
    "${AUTH_ARGS[@]}"
else
  xcodebuild \
    -exportArchive \
    -archivePath "${ARCHIVE_PATH}" \
    -exportOptionsPlist "${EXPORT_PLIST}" \
    -exportPath "${EXPORT_DIR}" \
    -allowProvisioningUpdates
fi

if [[ "${UPLOAD_TESTFLIGHT}" -eq 1 ]]; then
  echo "已直接上传构建至 App Store Connect TestFlight (Team ${TEAM_ID})。"
else
  IPA_FILE="$(find "${EXPORT_DIR}" -name '*.ipa' | head -n 1 || true)"
  if [[ -z "${IPA_FILE}" ]]; then
    echo "IPA 导出未生成文件，请检查本机 Apple Distribution 签名证书或 App Store Connect API Key。" >&2
    exit 1
  fi
  echo "iOS TestFlight IPA 已导出: ${IPA_FILE}"
fi
