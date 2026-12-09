// 引导页“扫描企业二维码”真开相机扫：用 WebView 自带的 getUserMedia 取后置摄像头画面，每 200 毫秒截一帧交给 jsQR 认码
// （cozmo/jsQR，Apache-2.0，打包时从 node_modules 拷进 www/vendor）。认到一个码就关相机，把文字交回去，和手动粘贴走同一条路。
// 不加原生扫码插件：安卓由 Capacitor 自带的网页权限转接申请相机，苹果由壳的媒体权限代理放行，三端共用这一份。

export function canScanWithCamera(win = globalThis.window) {
  return typeof win?.navigator?.mediaDevices?.getUserMedia === "function" && typeof win?.jsQR === "function";
}

/**
 * 在 videoEl 上开相机认码。返回 stop()，随时调都安全。
 * onResult(text) 认到码时调一次；onError(code) 相机打不开时调一次。
 */
export function startQrCamera(videoEl, { onResult, onError, win = globalThis.window, intervalMs = 200 } = {}) {
  let stream = null;
  let stopped = false;
  let timer = null;
  const canvas = win.document.createElement("canvas");
  const ctx = canvas.getContext("2d", { willReadFrequently: true });

  function stop() {
    stopped = true;
    if (timer !== null) win.clearTimeout(timer);
    timer = null;
    for (const track of stream?.getTracks?.() || []) {
      try { track.stop(); } catch {}
    }
    stream = null;
    try { videoEl.srcObject = null; } catch {}
  }

  function tick() {
    timer = null;
    if (stopped) return;
    const width = videoEl.videoWidth;
    const height = videoEl.videoHeight;
    if (videoEl.readyState >= 2 && width && height) {
      const scale = Math.min(1, 720 / Math.max(width, height));
      canvas.width = Math.round(width * scale);
      canvas.height = Math.round(height * scale);
      ctx.drawImage(videoEl, 0, 0, canvas.width, canvas.height);
      const frame = ctx.getImageData(0, 0, canvas.width, canvas.height);
      const code = win.jsQR(frame.data, frame.width, frame.height, { inversionAttempts: "attemptBoth" });
      if (code?.data) {
        stop();
        onResult?.(code.data);
        return;
      }
    }
    timer = win.setTimeout(tick, intervalMs);
  }

  async function begin() {
    try {
      stream = await win.navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: "environment" } },
        audio: false,
      });
    } catch {
      if (!stopped) {
        stopped = true;
        onError?.("mobile_qr_camera_denied");
      }
      return;
    }
    if (stopped) {
      stop();
      return;
    }
    videoEl.muted = true;
    videoEl.setAttribute("playsinline", "");
    videoEl.srcObject = stream;
    try { await videoEl.play(); } catch {}
    tick();
  }

  void begin();
  return stop;
}

/**
 * 从一张图片文件里认码（扫码页“从相册选择”）：图缩到长边 1600 以内画到画布上交给 jsQR。认不到返回空字符串。
 */
export async function decodeQrFromImageFile(file, { win = globalThis.window } = {}) {
  let bitmap;
  try {
    bitmap = await win.createImageBitmap(file);
  } catch {
    return "";
  }
  const scale = Math.min(1, 1600 / Math.max(bitmap.width, bitmap.height));
  const canvas = win.document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(bitmap.width * scale));
  canvas.height = Math.max(1, Math.round(bitmap.height * scale));
  const ctx = canvas.getContext("2d", { willReadFrequently: true });
  ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  bitmap.close?.();
  const frame = ctx.getImageData(0, 0, canvas.width, canvas.height);
  const code = win.jsQR(frame.data, frame.width, frame.height, { inversionAttempts: "attemptBoth" });
  return code?.data || "";
}
