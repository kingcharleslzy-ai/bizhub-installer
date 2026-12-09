#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MOBILE_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
VARIANT="release"
FRONTEND_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --debug)
      VARIANT="debug"
      shift
      ;;
    --frontend-dir)
      FRONTEND_ARGS=(--frontend-dir "$2")
      shift 2
      ;;
    *)
      echo "未知参数: $1 (支持 --debug, --frontend-dir <path>)" >&2
      exit 2
      ;;
  esac
done

echo "[1/4] 同步纯净通用前端包并更新 Capacitor Android 工程..."
if [[ ${#FRONTEND_ARGS[@]} -gt 0 ]]; then
  node "${SCRIPT_DIR}/sync-generic-web.mjs" "${FRONTEND_ARGS[@]}"
else
  node "${SCRIPT_DIR}/sync-generic-web.mjs"
fi

echo "[2/4] 执行公开仓库边界与零私有词门禁校验..."
node "${SCRIPT_DIR}/verify-mobile-boundary.mjs"

SDK_DIR="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
if [[ -z "${SDK_DIR}" ]]; then
  for candidate in "${HOME}/Library/Android/sdk" "/opt/homebrew/share/android-commandlinetools" "${HOME}/Android/Sdk"; do
    if [[ -d "${candidate}" ]]; then
      SDK_DIR="${candidate}"
      break
    fi
  done
fi

if [[ -z "${SDK_DIR}" || ! -d "${SDK_DIR}" ]]; then
  echo "未检测到 Android SDK（ANDROID_HOME / ~/Library/Android/sdk）。" >&2
  echo "请先执行: brew install --cask android-commandlinetools && sdkmanager \"platforms;android-36\" \"build-tools;36.0.0\"" >&2
  exit 1
fi

export ANDROID_HOME="${SDK_DIR}"
export ANDROID_SDK_ROOT="${SDK_DIR}"

echo "[3/4] 调用 Gradle 构建 Android 内测安装包 (${VARIANT})..."
pushd "${MOBILE_ROOT}/android" >/dev/null
chmod +x ./gradlew
if [[ "${VARIANT}" == "debug" ]]; then
  ./gradlew assembleDebug --no-daemon
  APK_SOURCE="$(find app/build/outputs/apk/debug -name '*.apk' | head -n 1)"
else
  ./gradlew assembleRelease --no-daemon
  APK_SOURCE="$(find app/build/outputs/apk/release -name '*.apk' | head -n 1)"
fi
popd >/dev/null

if [[ -z "${APK_SOURCE}" || ! -f "${MOBILE_ROOT}/android/${APK_SOURCE}" ]]; then
  echo "未找到构建产出的 APK 文件。" >&2
  exit 1
fi

mkdir -p "${MOBILE_ROOT}/out"
APK_OUT="${MOBILE_ROOT}/out/bizhub-bos-mobile-${VARIANT}.apk"
cp "${MOBILE_ROOT}/android/${APK_SOURCE}" "${APK_OUT}"

echo "[4/4] 校验 APK 数字签名..."
APKSIGNER_BIN="$(find "${SDK_DIR}/build-tools" -name apksigner 2>/dev/null | sort -V | tail -n 1 || true)"
if [[ -n "${APKSIGNER_BIN}" && -x "${APKSIGNER_BIN}" ]]; then
  "${APKSIGNER_BIN}" verify --verbose "${APK_OUT}"
else
  jarsigner -verify "${APK_OUT}"
fi

echo "Android 内测安装包已就绪: ${APK_OUT}"
