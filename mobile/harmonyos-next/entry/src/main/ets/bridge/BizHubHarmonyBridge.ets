import { abilityAccessCtrl, common } from '@kit.AbilityKit';
import { webview } from '@kit.ArkWeb';
import { asset } from '@kit.AssetStoreKit';
import { audio } from '@kit.AudioKit';
import { http } from '@kit.NetworkKit';
import { vibrator } from '@kit.SensorServiceKit';
import { url, util } from '@kit.ArkTS';

const SAMPLE_RATE_HZ: number = 16000;
const PRE_ROLL_BYTES: number = 4800; // 150ms @ 16kHz 1ch S16LE
const CHUNK_BYTES: number = 3200;    // 100ms @ 16kHz 1ch S16LE
const WARM_HOLD_MS: number = 15000;  // 15s post-release rapid follow-up warm hold window

const ASSET_ALIAS_ORIGIN: string = 'bizhub_workspace_origin';
const ASSET_ALIAS_SID: string = 'bizhub_workspace_sid';
const LEGACY_ASSET_ALIAS_TOKEN: string = 'bizhub_auth_token';

const LOCAL_SHELL_PREFIX: string = 'resource://rawfile/';
const LOCAL_SHELL_URL: string = 'resource://rawfile/www/index.html';
const LOCAL_OFFLINE_URL: string = 'resource://rawfile/www/index.html?offline=1';
const MOBILE_ENTRY_PATH: string = '/app/mobile';
const LOGIN_PATH: string = '/api/method/login';
const PROBE_PATH: string = '/api/method/bizhub_erp.api.desktop_boot';
const LOGOUT_PATH: string = '/api/method/logout';

class HarmonyPcmRingBuffer {
  private readonly capacity: number;
  private readonly storage: Uint8Array;
  private writeCursor: number = 0;
  private filledBytes: number = 0;

  constructor(capacityBytes: number = PRE_ROLL_BYTES) {
    this.capacity = Math.max(2, capacityBytes - (capacityBytes % 2));
    this.storage = new Uint8Array(this.capacity);
  }

  clear(): void {
    this.writeCursor = 0;
    this.filledBytes = 0;
    this.storage.fill(0);
  }

  write(chunk: Uint8Array): void {
    const aligned = chunk.byteLength - (chunk.byteLength % 2);
    if (aligned <= 0) {
      return;
    }
    if (aligned >= this.capacity) {
      this.storage.set(chunk.subarray(aligned - this.capacity, aligned), 0);
      this.writeCursor = 0;
      this.filledBytes = this.capacity;
      return;
    }
    const firstSpan = Math.min(aligned, this.capacity - this.writeCursor);
    this.storage.set(chunk.subarray(0, firstSpan), this.writeCursor);
    const secondSpan = aligned - firstSpan;
    if (secondSpan > 0) {
      this.storage.set(chunk.subarray(firstSpan, aligned), 0);
    }
    this.writeCursor = (this.writeCursor + aligned) % this.capacity;
    this.filledBytes = Math.min(this.capacity, this.filledBytes + aligned);
  }

  drain(): Uint8Array {
    if (this.filledBytes === 0) {
      return new Uint8Array(0);
    }
    const out = new Uint8Array(this.filledBytes);
    if (this.filledBytes < this.capacity) {
      out.set(this.storage.subarray(0, this.filledBytes), 0);
    } else {
      const firstPart = this.capacity - this.writeCursor;
      out.set(this.storage.subarray(this.writeCursor, this.capacity), 0);
      if (this.writeCursor > 0) {
        out.set(this.storage.subarray(0, this.writeCursor), firstPart);
      }
    }
    this.writeCursor = 0;
    this.filledBytes = 0;
    return out;
  }
}

export class BizHubHarmonyBridge {
  private static instance: BizHubHarmonyBridge | null = null;

  private uiContext: common.UIAbilityContext | null = null;
  private webController: webview.WebviewController | null = null;
  private nativeMessagePort: webview.WebMessagePort | null = null;

  private readonly ringBuffer: HarmonyPcmRingBuffer = new HarmonyPcmRingBuffer(PRE_ROLL_BYTES);
  private pendingStream: Uint8Array = new Uint8Array(0);
  private capturer: audio.AudioCapturer | null = null;
  private captureMode: string = 'idle'; // 'idle' | 'warmed' | 'streaming'
  private warmHoldTimerId: number = -1;
  private cachedOrigin: string = '';
  private onBoundOriginChanged?: (newOrigin: string) => void;

  private readonly textEncoder: util.TextEncoder = new util.TextEncoder();
  private readonly textDecoder: util.TextDecoder = util.TextDecoder.create('utf-8');
  private readonly base64Helper: util.Base64Helper = new util.Base64Helper();

  static shared(): BizHubHarmonyBridge {
    if (!BizHubHarmonyBridge.instance) {
      BizHubHarmonyBridge.instance = new BizHubHarmonyBridge();
    }
    return BizHubHarmonyBridge.instance;
  }

  attachAbilityContext(ctx: common.UIAbilityContext): void {
    this.uiContext = ctx;
    const saved = this.readAssetSync(ASSET_ALIAS_ORIGIN) ?? '';
    this.cachedOrigin = this.validateHttpsOrigin(saved) ?? '';
  }

  attachWebController(controller: webview.WebviewController, port: webview.WebMessagePort | null): void {
    this.webController = controller;
    this.nativeMessagePort = port;
  }

  setOnBoundOriginChanged(listener?: (newOrigin: string) => void): void {
    this.onBoundOriginChanged = listener;
  }

  getBoundOriginForHost(): string {
    return this.cachedOrigin;
  }

  private notifyBoundOriginChangedSync(nextOrigin: string): void {
    if (this.onBoundOriginChanged) {
      try {
        this.onBoundOriginChanged(nextOrigin);
      } catch (_) {
      }
    }
  }

  private async refreshHostBindingsBeforeNavigation(nextOrigin: string): Promise<void> {
    this.notifyBoundOriginChangedSync(nextOrigin);
    await new Promise<void>((resolve) => {
      setTimeout(() => {
        resolve();
      }, 0);
    });
  }

  restoreSavedSessionOnBoot(): boolean {
    const savedSid = this.readAssetSync(ASSET_ALIAS_SID) ?? '';
    if (this.cachedOrigin.length === 0 || savedSid.length === 0 || !this.webController) {
      return false;
    }
    const targetOrigin = this.cachedOrigin;
    this.seedSessionCookie(targetOrigin, savedSid);
    this.notifyBoundOriginChangedSync(targetOrigin);
    setTimeout(() => {
      try {
        this.webController?.loadUrl(`${targetOrigin}${MOBILE_ENTRY_PATH}`);
      } catch (_) {
      }
    }, 0);
    return true;
  }

  shouldInterceptNavigation(targetUrl: string): boolean {
    if (!targetUrl || targetUrl.length === 0) {
      return false;
    }
    if (targetUrl.startsWith(LOCAL_SHELL_PREFIX)) {
      return false;
    }
    const targetOrigin = this.canonicalHttpsOrHttpOrigin(targetUrl);
    if (this.cachedOrigin.length > 0 && targetOrigin === this.cachedOrigin) {
      try {
        const parsed = url.URL.parseURL(targetUrl);
        if (parsed.pathname === LOGOUT_PATH) {
          this.switchWorkspace();
          return true;
        }
      } catch (_) {
      }
      return false;
    }
    if (targetOrigin && (targetOrigin.startsWith('https://') || targetOrigin.startsWith('http://'))) {
      try {
        this.uiContext?.openLink(targetUrl, { appLinkingOnly: false });
      } catch (_) {
      }
    }
    return true;
  }

  handleMainFrameLoadError(failedUrl: string): void {
    if (!failedUrl || this.cachedOrigin.length === 0) {
      return;
    }
    const failedOrigin = this.canonicalHttpsOrHttpOrigin(failedUrl);
    if (failedOrigin === this.cachedOrigin && this.webController) {
      try {
        this.webController.loadUrl(LOCAL_OFFLINE_URL);
      } catch (_) {
      }
    }
  }

  getWorkspaceOrigin(): string {
    if (!this.isCurrentPageTrusted(false)) {
      return '';
    }
    return this.cachedOrigin;
  }

  setWorkspaceOrigin(origin: string): void {
    if (!this.isCurrentPageTrusted(true)) {
      throw new Error('native_bridge_origin_denied');
    }
    const trimmed = origin.trim();
    if (trimmed.length === 0) {
      this.cachedOrigin = '';
      this.removeAssetSync(ASSET_ALIAS_ORIGIN);
      this.removeAssetSync(ASSET_ALIAS_SID);
      this.notifyBoundOriginChangedSync('');
      return;
    }
    const validated = this.validateHttpsOrigin(trimmed);
    if (!validated) {
      throw new Error('mobile_workspace_url_invalid');
    }
    this.cachedOrigin = validated;
    this.writeAssetSync(ASSET_ALIAS_ORIGIN, validated);
    // 和安卓同样：网页自己绑定企业（扫码登录）时清掉以前原生登录留下的旧凭证，免得下次打开被种回去盖掉新登录。
    // 原生账号密码登录不走这里，自己写保险箱（biz-data-hub #4004）。
    this.removeAssetSync(ASSET_ALIAS_SID);
    this.notifyBoundOriginChangedSync(validated);
  }

  async resolveAccountDirectory(requestedUrl: string, bodyText: string): Promise<string> {
    if (!this.isCurrentPageTrusted(true)) {
      return JSON.stringify({ ok: false, status: 403, errorCode: 'native_bridge_origin_denied' });
    }
    const bundledResult = this.readBundledAccountDirectoryResolveUrl();
    if (!bundledResult.url) {
      return JSON.stringify({ ok: false, status: 0, errorCode: bundledResult.errorCode });
    }
    const trimmedRequested = (requestedUrl ?? '').trim();
    if (trimmedRequested.length > 0) {
      const normalizedReq = this.validateExactHttpsEndpointUrl(trimmedRequested);
      if (!normalizedReq || normalizedReq !== bundledResult.url) {
        return JSON.stringify({ ok: false, status: 0, errorCode: 'desktop_account_directory_url_invalid' });
      }
    }
    const reqBytes = this.textEncoder.encodeInto(bodyText ?? '');
    if (reqBytes.byteLength === 0 || reqBytes.byteLength > 4096) {
      return JSON.stringify({ ok: false, status: 0, errorCode: 'desktop_account_id_invalid' });
    }

    const client = http.createHttp();
    const maxBytes = 64 * 1024 + 1;
    try {
      const resp = await client.request(bundledResult.url, {
        method: http.RequestMethod.POST,
        connectTimeout: 10000,
        readTimeout: 10000,
        expectDataType: http.HttpDataType.STRING,
        header: {
          'Content-Type': 'application/json',
          'Accept': 'application/json'
        },
        extraData: bodyText
      });
      const text = typeof resp.result === 'string' ? resp.result : '';
      if (this.textEncoder.encodeInto(text).byteLength > maxBytes) {
        return JSON.stringify({ ok: false, status: 0, errorCode: 'desktop_account_directory_response_size_invalid' });
      }
      return JSON.stringify({
        ok: true,
        status: resp.responseCode,
        bodyText: text
      });
    } catch (err) {
      const errObj = err as Record<string, Object>;
      const code = Number(errObj?.['code'] ?? 0);
      // NetworkKit CURLE_OPERATION_TIMEDOUT = 2300028
      const mapped = code === 2300028
        ? 'desktop_account_directory_timeout'
        : 'desktop_account_directory_unreachable';
      return JSON.stringify({ ok: false, status: 0, errorCode: mapped });
    } finally {
      client.destroy();
    }
  }

  async loginWorkspace(origin: string, accountId: string, password: string): Promise<string> {
    if (!this.isCurrentPageTrusted(true)) {
      return JSON.stringify({ ok: false, status: 403, errorCode: 'native_bridge_origin_denied' });
    }
    const cleanOrigin = this.validateHttpsOrigin(origin);
    if (!cleanOrigin) {
      return JSON.stringify({ ok: false, status: 0, errorCode: 'mobile_workspace_url_invalid' });
    }
    const cleanUser = accountId.trim();
    if (cleanUser.length === 0 || cleanUser.length > 256) {
      return JSON.stringify({ ok: false, status: 0, errorCode: 'desktop_account_id_invalid' });
    }
    if (!password || password.length === 0 || password.length > 1024) {
      return JSON.stringify({ ok: false, status: 0, errorCode: 'mobile_login_password_required' });
    }

    const client = http.createHttp();
    try {
      const loginResp = await client.request(`${cleanOrigin}${LOGIN_PATH}`, {
        method: http.RequestMethod.POST,
        connectTimeout: 15000,
        readTimeout: 15000,
        expectDataType: http.HttpDataType.STRING,
        header: {
          'Content-Type': 'application/json',
          'Accept': 'application/json'
        },
        extraData: JSON.stringify({ usr: cleanUser, pwd: password })
      });

      const status = loginResp.responseCode;
      if (status < 200 || status >= 300) {
        return JSON.stringify({ ok: false, status: status, errorCode: this.classifyStatus(status) });
      }

      const loginBodyStr = typeof loginResp.result === 'string' ? loginResp.result : '';
      let fullName = '';
      try {
        const loginObj = JSON.parse(loginBodyStr) as Record<string, Object>;
        if (!loginObj || typeof loginObj !== 'object') {
          return JSON.stringify({ ok: false, status: status, errorCode: 'mobile_login_server_unreachable' });
        }
        if (typeof loginObj['full_name'] === 'string') {
          fullName = (loginObj['full_name'] as string).trim();
        }
      } catch (_) {
        return JSON.stringify({ ok: false, status: status, errorCode: 'mobile_login_server_unreachable' });
      }

      const cookieDump = `${loginResp.cookies ?? ''}\n${this.extractSetCookieHeader(loginResp.header)}`;
      const sid = this.extractValidSid(cookieDump);
      if (!sid) {
        return JSON.stringify({ ok: false, status: 401, errorCode: 'mobile_login_invalid_credentials' });
      }

      const probeResp = await client.request(`${cleanOrigin}${PROBE_PATH}`, {
        method: http.RequestMethod.GET,
        connectTimeout: 15000,
        readTimeout: 15000,
        expectDataType: http.HttpDataType.STRING,
        header: {
          'Accept': 'application/json',
          'Cookie': `sid=${sid}`
        }
      });

      const probeStatus = probeResp.responseCode;
      if (probeStatus !== 200) {
        return JSON.stringify({ ok: false, status: probeStatus, errorCode: this.classifyStatus(probeStatus) });
      }

      const probeBodyStr = typeof probeResp.result === 'string' ? probeResp.result : '';
      let verifiedUser = '';
      try {
        const probeObj = JSON.parse(probeBodyStr) as Record<string, Record<string, Object>>;
        const msg = probeObj ? probeObj['message'] : undefined;
        if (msg && typeof msg['user'] === 'string') {
          verifiedUser = (msg['user'] as string).trim();
        }
      } catch (_) {
        return JSON.stringify({ ok: false, status: probeStatus, errorCode: 'mobile_login_server_unreachable' });
      }

      if (verifiedUser === 'Guest') {
        return JSON.stringify({ ok: false, status: 401, errorCode: 'mobile_login_invalid_credentials' });
      }
      if (verifiedUser.length === 0) {
        return JSON.stringify({ ok: false, status: probeStatus, errorCode: 'mobile_login_server_unreachable' });
      }

      this.cachedOrigin = cleanOrigin;
      this.writeAssetSync(ASSET_ALIAS_ORIGIN, cleanOrigin);
      this.writeAssetSync(ASSET_ALIAS_SID, sid);
      this.seedSessionCookie(cleanOrigin, sid);
      await this.refreshHostBindingsBeforeNavigation(cleanOrigin);

      const targetUrl = `${cleanOrigin}${MOBILE_ENTRY_PATH}`;
      if (this.webController) {
        try {
          this.webController.loadUrl(targetUrl);
        } catch (_) {
        }
      }

      const accountName = (fullName.length > 0 ? fullName : verifiedUser).slice(0, 128);
      return JSON.stringify({
        ok: true,
        status: 200,
        origin: cleanOrigin,
        targetUrl: targetUrl,
        user: verifiedUser,
        accountName: accountName,
        navigated: true
      });
    } catch (_) {
      return JSON.stringify({ ok: false, status: 0, errorCode: 'mobile_login_server_unreachable' });
    } finally {
      client.destroy();
    }
  }

  reconnectWorkspace(): boolean {
    if (!this.isCurrentPageTrusted(false) || this.cachedOrigin.length === 0 || !this.webController) {
      return false;
    }
    const targetOrigin = this.cachedOrigin;
    const savedSid = this.readAssetSync(ASSET_ALIAS_SID) ?? '';
    if (savedSid.length > 0) {
      this.seedSessionCookie(targetOrigin, savedSid);
    }
    this.notifyBoundOriginChangedSync(targetOrigin);
    setTimeout(() => {
      try {
        this.webController?.loadUrl(`${targetOrigin}${MOBILE_ENTRY_PATH}`);
      } catch (_) {
      }
    }, 0);
    return true;
  }

  haptic(style: string): void {
    if (!this.isCurrentPageTrusted(false)) {
      return;
    }
    const durationMs: number = style === 'warning' ? 32 : (style === 'medium' ? 20 : 10);
    try {
      vibrator.startVibration(
        { type: 'time', duration: durationMs },
        { id: 0, usage: 'touch' }
      );
    } catch (_) {
      // Ignore on devices without vibration motor
    }
  }

  async switchWorkspace(): Promise<void> {
    if (!this.isCurrentPageTrusted(false)) {
      return;
    }
    await this.voiceRelease();
    const oldOrigin = this.cachedOrigin;
    const oldSid = this.readAssetSync(ASSET_ALIAS_SID) ?? '';
    this.cachedOrigin = '';
    this.removeAssetSync(ASSET_ALIAS_SID);
    this.removeAssetSync(ASSET_ALIAS_ORIGIN);
    this.removeAssetSync(LEGACY_ASSET_ALIAS_TOKEN);
    if (oldOrigin.length > 0) {
      this.sendBestEffortLogout(oldOrigin, oldSid);
    }
    try {
      webview.WebCookieManager.clearAllCookiesSync();
    } catch (_) {
    }
    await this.refreshHostBindingsBeforeNavigation('');
    if (this.webController) {
      try {
        const currentUrl = this.webController.getUrl();
        if (!currentUrl.startsWith(LOCAL_SHELL_PREFIX)) {
          this.webController.loadUrl(LOCAL_SHELL_URL);
        }
      } catch (_) {
      }
    }
  }

  async voiceStart(): Promise<void> {
    if (!this.isCurrentPageTrusted(false)) {
      throw new Error('native_bridge_origin_denied');
    }
    this.cancelWarmHoldTimer();
    this.haptic('light');
    const granted = await this.ensureMicrophonePermission();
    if (!granted) {
      throw new Error('voice_permission_denied');
    }
    const wasWarmed = (this.captureMode === 'warmed');
    const ok = await this.ensureCapturerRunning();
    if (!ok) {
      throw new Error('voice_engine_failed');
    }
    const preRoll = wasWarmed ? this.ringBuffer.drain() : new Uint8Array(0);
    this.ringBuffer.clear();
    this.pendingStream = preRoll;
    this.captureMode = 'streaming';
    this.flushFullChunks();
  }

  async voiceStop(): Promise<void> {
    if (!this.isCurrentPageTrusted(false)) {
      return;
    }
    this.haptic('medium');
    if (this.captureMode === 'streaming') {
      this.flushFullChunks();
      const aligned = this.pendingStream.byteLength - (this.pendingStream.byteLength % 2);
      if (aligned > 0) {
        this.emitPcmChunk(this.pendingStream.subarray(0, aligned));
      }
      this.pendingStream = new Uint8Array(0);
      this.ringBuffer.clear();
      this.captureMode = 'warmed';
      this.scheduleWarmHoldExpiry();
    }
  }

  async voiceRelease(): Promise<void> {
    this.cancelWarmHoldTimer();
    this.captureMode = 'idle';
    const current = this.capturer;
    this.capturer = null;
    if (current) {
      try {
        current.off('readData');
        await current.stop();
      } catch (_) {
      }
      try {
        await current.release();
      } catch (_) {
      }
    }
    this.pendingStream = new Uint8Array(0);
    this.ringBuffer.clear();
  }

  private cancelWarmHoldTimer(): void {
    if (this.warmHoldTimerId !== -1) {
      clearTimeout(this.warmHoldTimerId);
      this.warmHoldTimerId = -1;
    }
  }

  private scheduleWarmHoldExpiry(): void {
    this.cancelWarmHoldTimer();
    this.warmHoldTimerId = setTimeout(() => {
      this.warmHoldTimerId = -1;
      if (this.captureMode !== 'streaming') {
        this.voiceRelease();
      }
    }, WARM_HOLD_MS);
  }

  private isCurrentPageTrusted(requireLocalShell: boolean): boolean {
    if (!this.webController) {
      return true;
    }
    let currentUrl = '';
    try {
      currentUrl = this.webController.getUrl();
    } catch (_) {
      return false;
    }
    if (currentUrl.startsWith(LOCAL_SHELL_PREFIX)) {
      return true;
    }
    if (requireLocalShell) {
      return false;
    }
    const currentOrigin = this.canonicalHttpsOrHttpOrigin(currentUrl);
    return this.cachedOrigin.length > 0 && currentOrigin === this.cachedOrigin;
  }

  private validateHttpsOrigin(raw: string): string | null {
    const trimmed = raw.trim();
    if (trimmed.length === 0 || trimmed.length > 300) {
      return null;
    }
    try {
      const parsed = url.URL.parseURL(trimmed);
      if (parsed.protocol.toLowerCase() !== 'https:' || parsed.username.length > 0 || parsed.password.length > 0) {
        return null;
      }
      if (parsed.search.length > 0 || parsed.hash.length > 0 || !parsed.hostname.includes('.')) {
        return null;
      }
      const host = parsed.hostname.toLowerCase();
      const portPart = (parsed.port.length > 0 && parsed.port !== '443') ? `:${parsed.port}` : '';
      return `https://${host}${portPart}`;
    } catch (_) {
      return null;
    }
  }

  private validateExactHttpsEndpointUrl(raw: string): string | null {
    const trimmed = raw.trim();
    if (trimmed.length === 0 || trimmed.length > 500) {
      return null;
    }
    try {
      const parsed = url.URL.parseURL(trimmed);
      if (parsed.protocol.toLowerCase() !== 'https:' || parsed.username.length > 0 || parsed.password.length > 0) {
        return null;
      }
      if (parsed.search.length > 0 || parsed.hash.length > 0 || !parsed.hostname.includes('.')) {
        return null;
      }
      return parsed.toString();
    } catch (_) {
      return null;
    }
  }

  private readBundledAccountDirectoryResolveUrl(): { url: string | null; errorCode: string } {
    if (!this.uiContext) {
      return { url: null, errorCode: 'desktop_account_directory_unreachable' };
    }
    try {
      const rawBytes = this.uiContext.resourceManager.getRawFileContentSync('www/config/account-directory.json');
      const rawText = this.textDecoder.decodeToString(rawBytes);
      const parsed = JSON.parse(rawText) as Record<string, Object>;
      if (!parsed || typeof parsed !== 'object') {
        return { url: null, errorCode: 'desktop_account_directory_shape_invalid' };
      }
      if (parsed['schema_version'] !== 'bizhub.desktop-account-directory.v1') {
        return { url: null, errorCode: 'desktop_account_directory_schema_invalid' };
      }
      if (parsed['resolve_url'] === null) {
        return { url: null, errorCode: 'desktop_account_directory_not_configured' };
      }
      const resolveUrl = typeof parsed['resolve_url'] === 'string'
        ? this.validateExactHttpsEndpointUrl(parsed['resolve_url'] as string)
        : null;
      if (!resolveUrl) {
        return { url: null, errorCode: 'desktop_account_directory_url_invalid' };
      }
      return { url: resolveUrl, errorCode: '' };
    } catch (_) {
      return { url: null, errorCode: 'desktop_account_directory_shape_invalid' };
    }
  }

  private canonicalHttpsOrHttpOrigin(rawUrl: string): string | null {
    try {
      const parsed = url.URL.parseURL(rawUrl);
      if (parsed.username.length > 0 || parsed.password.length > 0 || parsed.hostname.length === 0) {
        return null;
      }
      const proto = parsed.protocol.toLowerCase();
      const host = parsed.hostname.toLowerCase();
      if (proto === 'https:') {
        const portPart = (parsed.port.length > 0 && parsed.port !== '443') ? `:${parsed.port}` : '';
        return `https://${host}${portPart}`;
      }
      if (proto === 'http:') {
        const portPart = (parsed.port.length > 0 && parsed.port !== '80') ? `:${parsed.port}` : '';
        return `http://${host}${portPart}`;
      }
      return null;
    } catch (_) {
      return null;
    }
  }

  private classifyStatus(status: number): string {
    if (status === 401 || status === 403) {
      return 'mobile_login_invalid_credentials';
    }
    if (status === 429) {
      return 'mobile_login_rate_limited';
    }
    return 'mobile_login_server_unreachable';
  }

  private extractSetCookieHeader(headerObj: Object | undefined): string {
    if (!headerObj || typeof headerObj !== 'object') {
      return '';
    }
    const map = headerObj as Record<string, Object>;
    const val = map['set-cookie'] ?? map['Set-Cookie'];
    if (Array.isArray(val)) {
      return val.join('\n');
    }
    return typeof val === 'string' ? val : '';
  }

  private extractValidSid(rawCookieText: string): string | null {
    const regex = /(?:^|[\r\n]|,\s*(?=[A-Za-z0-9_-]+=))sid=([^;\r\n,\s]+)/gi;
    let latest: string | null = null;
    let match = regex.exec(rawCookieText);
    while (match !== null) {
      const candidate = (match[1] ?? '').trim();
      if (candidate.length > 0 && candidate.toLowerCase() !== 'guest' && candidate.toLowerCase() !== 'deleted') {
        latest = candidate;
      }
      match = regex.exec(rawCookieText);
    }
    return latest;
  }

  private seedSessionCookie(cleanOrigin: string, sid: string): void {
    try {
      webview.WebCookieManager.configCookieSync(
        cleanOrigin,
        `sid=${sid}; Path=/; Secure; HttpOnly; SameSite=Lax`
      );
      webview.WebCookieManager.saveCookieAsync();
    } catch (_) {
    }
  }

  private sendBestEffortLogout(origin: string, sid: string): void {
    const client = http.createHttp();
    client.request(`${origin}${LOGOUT_PATH}`, {
      method: http.RequestMethod.POST,
      connectTimeout: 4000,
      readTimeout: 4000,
      header: sid.length > 0 ? { 'Accept': 'application/json', 'Cookie': `sid=${sid}` } : { 'Accept': 'application/json' }
    }).finally(() => {
      client.destroy();
    });
  }

  private async ensureMicrophonePermission(): Promise<boolean> {
    if (!this.uiContext) {
      return false;
    }
    try {
      const atManager = abilityAccessCtrl.createAtManager();
      const res = await atManager.requestPermissionsFromUser(
        this.uiContext,
        ['ohos.permission.MICROPHONE']
      );
      return res.authResults.length > 0 && res.authResults[0] === 0;
    } catch (_) {
      return false;
    }
  }

  private async ensureCapturerRunning(): Promise<boolean> {
    if (this.capturer && this.captureMode !== 'idle') {
      return true;
    }
    await this.voiceRelease();
    const streamInfo: audio.AudioStreamInfo = {
      samplingRate: audio.AudioSamplingRate.SAMPLE_RATE_16000,
      channels: audio.AudioChannel.CHANNEL_1,
      sampleFormat: audio.AudioSampleFormat.SAMPLE_FORMAT_S16LE,
      encodingType: audio.AudioEncodingType.ENCODING_TYPE_RAW
    };
    const capturerInfo: audio.AudioCapturerInfo = {
      source: audio.SourceType.SOURCE_TYPE_VOICE_RECOGNITION,
      capturerFlags: 0
    };
    const options: audio.AudioCapturerOptions = {
      streamInfo: streamInfo,
      capturerInfo: capturerInfo
    };
    try {
      const created = await audio.createAudioCapturer(options);
      this.ringBuffer.clear();
      this.pendingStream = new Uint8Array(0);
      this.captureMode = 'warmed';
      created.on('readData', (buffer: ArrayBuffer) => {
        const bytes = new Uint8Array(buffer);
        if (this.captureMode === 'warmed') {
          this.ringBuffer.write(bytes);
        } else if (this.captureMode === 'streaming') {
          const merged = new Uint8Array(this.pendingStream.byteLength + bytes.byteLength);
          merged.set(this.pendingStream, 0);
          merged.set(bytes, this.pendingStream.byteLength);
          this.pendingStream = merged;
          this.flushFullChunks();
        }
      });
      await created.start();
      this.capturer = created;
      return true;
    } catch (_) {
      await this.voiceRelease();
      return false;
    }
  }

  private flushFullChunks(): void {
    while (this.pendingStream.byteLength >= CHUNK_BYTES) {
      const chunk = this.pendingStream.slice(0, CHUNK_BYTES);
      this.pendingStream = this.pendingStream.slice(CHUNK_BYTES);
      this.emitPcmChunk(chunk);
    }
  }

  private emitPcmChunk(chunk: Uint8Array): void {
    const rms = this.computeRms0To100(chunk);
    const b64 = this.base64Helper.encodeToStringSync(chunk);
    if (this.nativeMessagePort) {
      try {
        this.nativeMessagePort.postMessageEvent(JSON.stringify({ pcmBase64: b64, rms: rms }));
      } catch (_) {
      }
    }
    if (this.webController) {
      try {
        this.webController.runJavaScript(
          `window.__onBizHubHarmonyVoiceChunk && window.__onBizHubHarmonyVoiceChunk("${b64}", ${rms});`
        );
      } catch (_) {
      }
    }
  }

  private computeRms0To100(pcm: Uint8Array): number {
    const sampleCount = Math.floor(pcm.byteLength / 2);
    if (sampleCount === 0) {
      return 0;
    }
    const view = new DataView(pcm.buffer, pcm.byteOffset, sampleCount * 2);
    let sumSq = 0;
    for (let i = 0; i < sampleCount; i++) {
      const sample = view.getInt16(i * 2, true) / 32768.0;
      sumSq += sample * sample;
    }
    const rms = Math.sqrt(sumSq / sampleCount);
    return Math.min(100, Math.max(0, Math.round(rms * 320)));
  }

  private writeAssetSync(aliasStr: string, secretStr: string): void {
    this.removeAssetSync(aliasStr);
    const attr: asset.AssetMap = new Map();
    attr.set(asset.Tag.ALIAS, this.textEncoder.encodeInto(aliasStr));
    attr.set(asset.Tag.SECRET, this.textEncoder.encodeInto(secretStr));
    attr.set(asset.Tag.ACCESSIBILITY, asset.Accessibility.DEVICE_FIRST_UNLOCKED);
    try {
      asset.addSync(attr);
    } catch (_) {
    }
  }

  private readAssetSync(aliasStr: string): string | null {
    const query: asset.AssetMap = new Map();
    query.set(asset.Tag.ALIAS, this.textEncoder.encodeInto(aliasStr));
    query.set(asset.Tag.RETURN_TYPE, asset.ReturnType.ALL);
    try {
      const results: Array<asset.AssetMap> = asset.querySync(query);
      if (results.length === 0) {
        return null;
      }
      const secretBytes = results[0].get(asset.Tag.SECRET) as Uint8Array | undefined;
      if (!secretBytes) {
        return null;
      }
      return this.textDecoder.decodeToString(secretBytes);
    } catch (_) {
      return null;
    }
  }

  private removeAssetSync(aliasStr: string): void {
    const query: asset.AssetMap = new Map();
    query.set(asset.Tag.ALIAS, this.textEncoder.encodeInto(aliasStr));
    try {
      asset.removeSync(query);
    } catch (_) {
    }
  }
}
