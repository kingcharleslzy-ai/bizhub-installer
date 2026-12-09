import { abilityAccessCtrl, common } from '@kit.AbilityKit';
import { webview } from '@kit.ArkWeb';
import { asset } from '@kit.AssetStoreKit';
import { audio } from '@kit.AudioKit';
import { vibrator } from '@kit.SensorServiceKit';
import { util } from '@kit.ArkTS';

const SAMPLE_RATE_HZ: number = 16000;
const PRE_ROLL_BYTES: number = 4800; // 150ms @ 16kHz 1ch S16LE
const CHUNK_BYTES: number = 3200;    // 100ms @ 16kHz 1ch S16LE

const ASSET_ALIAS_ORIGIN: string = 'bizhub_workspace_origin';
const ASSET_ALIAS_TOKEN: string = 'bizhub_auth_token';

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
  private cachedOrigin: string = '';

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
    this.cachedOrigin = this.readAssetSync(ASSET_ALIAS_ORIGIN) ?? '';
  }

  attachWebController(controller: webview.WebviewController, port: webview.WebMessagePort | null): void {
    this.webController = controller;
    this.nativeMessagePort = port;
  }

  getWorkspaceOrigin(): string {
    return this.cachedOrigin;
  }

  setWorkspaceOrigin(origin: string): void {
    const trimmed = origin.trim();
    if (trimmed.length === 0) {
      this.cachedOrigin = '';
      this.removeAssetSync(ASSET_ALIAS_ORIGIN);
      return;
    }
    if (!trimmed.startsWith('https://') || trimmed.length > 300) {
      throw new Error('mobile_workspace_url_invalid');
    }
    this.cachedOrigin = trimmed;
    this.writeAssetSync(ASSET_ALIAS_ORIGIN, trimmed);
  }

  getAuthToken(): string {
    return this.readAssetSync(ASSET_ALIAS_TOKEN) ?? '';
  }

  setAuthToken(token: string): void {
    if (!token || token.length === 0) {
      this.removeAssetSync(ASSET_ALIAS_TOKEN);
      return;
    }
    this.writeAssetSync(ASSET_ALIAS_TOKEN, token);
  }

  haptic(style: string): void {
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
    await this.voiceRelease();
    this.cachedOrigin = '';
    this.removeAssetSync(ASSET_ALIAS_TOKEN);
    this.removeAssetSync(ASSET_ALIAS_ORIGIN);
    try {
      webview.WebCookieManager.clearAllCookiesSync();
    } catch (_) {
    }
  }

  async voiceWarmup(): Promise<boolean> {
    const granted = await this.ensureMicrophonePermission();
    if (!granted) {
      return false;
    }
    return await this.ensureCapturerRunning();
  }

  async voiceStart(): Promise<void> {
    this.haptic('light');
    const granted = await this.ensureMicrophonePermission();
    if (!granted) {
      throw new Error('voice_permission_denied');
    }
    const ok = await this.ensureCapturerRunning();
    if (!ok) {
      throw new Error('voice_engine_failed');
    }
    const preRoll = this.ringBuffer.drain();
    this.pendingStream = preRoll;
    this.captureMode = 'streaming';
    this.flushFullChunks();
  }

  async voiceStop(): Promise<void> {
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
    }
  }

  async voiceRelease(): Promise<void> {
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
