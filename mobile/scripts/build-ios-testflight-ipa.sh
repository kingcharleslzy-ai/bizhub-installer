#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MOBILE_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
UPLOAD_TESTFLIGHT=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --upload-testflight)
      UPLOAD_TESTFLIGHT=1
      shift
      ;;
    *)
      echo "未知参数: $1 (支持 --upload-testflight)" >&2
      exit 2
      ;;
  esac
done

TEAM_ID="${BIZHUB_APPLE_TEAM_ID:-}"
if [[ -z "${TEAM_ID}" ]]; then
  for local_cfg in "${MOBILE_ROOT}/ios/LocalSigning.xcconfig" "${MOBILE_ROOT}/ios/App/LocalSigning.xcconfig"; do
    if [[ -f "${local_cfg}" ]]; then
      parsed_id="$(sed -nE 's/^[[:space:]]*(BIZHUB_APPLE_TEAM_ID|DEVELOPMENT_TEAM)[[:space:]]*=[[:space:]]*([A-Z0-9]{10})[[:space:]]*$/\2/p' "${local_cfg}" | tail -n 1)"
      if [[ -n "${parsed_id}" ]]; then
        TEAM_ID="${parsed_id}"
        break
      fi
    fi
  done
fi

if [[ ! "${TEAM_ID}" =~ ^[A-Z0-9]{10}$ ]]; then
  echo "缺少有效的苹果开发者团队号（10 位大写字母或数字）。" >&2
  echo "请通过环境变量 BIZHUB_APPLE_TEAM_ID=<你的苹果团队号> 传入，或写在本机不入库的 mobile/ios/LocalSigning.xcconfig 中。" >&2
  exit 1
fi

if [[ -z "${DEVELOPER_DIR:-}" && -d "/Applications/Xcode.app/Contents/Developer" ]]; then
  export DEVELOPER_DIR="/Applications/Xcode.app/Contents/Developer"
fi

if ! xcodebuild -version >/dev/null 2>&1; then
  echo "未检测到完整 Xcode.app（当前仅安装 CommandLineTools）。" >&2
  echo "请确保 /Applications/Xcode.app 已就位，或设置 DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer。" >&2
  exit 1
fi

echo "[1/4] 同步纯净中立引导壳与离线商贸样板间到 Capacitor iOS 工程..."
node "${SCRIPT_DIR}/sync-generic-web.mjs"

echo "[2/4] 执行公开仓库边界与零私有标识门禁校验..."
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

TEMP_EXPORT_PLIST="$(mktemp "${TMPDIR:-/tmp}/bizhub-export-options.XXXXXX.plist")"
trap 'rm -f "${TEMP_EXPORT_PLIST}"' EXIT

EXPORT_DESTINATION="export"
if [[ "${UPLOAD_TESTFLIGHT}" -eq 1 ]]; then
  EXPORT_DESTINATION="upload"
fi

cat > "${TEMP_EXPORT_PLIST}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>destination</key>
	<string>${EXPORT_DESTINATION}</string>
	<key>manageAppVersionAndBuildNumber</key>
	<true/>
	<key>method</key>
	<string>app-store-connect</string>
	<key>signingStyle</key>
	<string>automatic</string>
	<key>stripSwiftSymbols</key>
	<true/>
	<key>teamID</key>
	<string>${TEAM_ID}</string>
	<key>uploadSymbols</key>
	<true/>
</dict>
</plist>
EOF

echo "[3/4] 调用 xcodebuild archive 归档签名工程..."
if [[ ${#AUTH_ARGS[@]} -gt 0 ]]; then
  xcodebuild \
    -project "${MOBILE_ROOT}/ios/App/App.xcodeproj" \
    -scheme App \
    -configuration Release \
    -destination "generic/platform=iOS" \
    -archivePath "${ARCHIVE_PATH}" \
    BIZHUB_APPLE_TEAM_ID="${TEAM_ID}" \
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
    BIZHUB_APPLE_TEAM_ID="${TEAM_ID}" \
    DEVELOPMENT_TEAM="${TEAM_ID}" \
    -allowProvisioningUpdates \
    archive
fi

echo "[4/4] 导出 TestFlight IPA 内测安装包..."
if [[ ${#AUTH_ARGS[@]} -gt 0 ]]; then
  xcodebuild \
    -exportArchive \
    -archivePath "${ARCHIVE_PATH}" \
    -exportOptionsPlist "${TEMP_EXPORT_PLIST}" \
    -exportPath "${EXPORT_DIR}" \
    -allowProvisioningUpdates \
    "${AUTH_ARGS[@]}"
else
  xcodebuild \
    -exportArchive \
    -archivePath "${ARCHIVE_PATH}" \
    -exportOptionsPlist "${TEMP_EXPORT_PLIST}" \
    -exportPath "${EXPORT_DIR}" \
    -allowProvisioningUpdates
fi

if [[ "${UPLOAD_TESTFLIGHT}" -eq 1 ]]; then
  echo "已直接上传构建至 App Store Connect TestFlight。"
else
  IPA_FILE="$(find "${EXPORT_DIR}" -name '*.ipa' | head -n 1 || true)"
  if [[ -z "${IPA_FILE}" ]]; then
    echo "IPA 导出未生成文件，请检查本机 Apple Distribution 签名证书或 App Store Connect API Key。" >&2
    exit 1
  fi
  echo "iOS TestFlight IPA 已导出: ${IPA_FILE}"
fi
