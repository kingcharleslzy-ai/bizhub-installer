export const VOICE_SAMPLE_RATE = 16_000;
export const VOICE_CHANNELS = 1;
export const VOICE_BYTES_PER_SAMPLE = 2; // 16-bit S16LE
export const PRE_ROLL_MS = 150;
export const CHUNK_MS = 100;
export const WARM_HOLD_MS = 15_000; // 15s post-release rapid follow-up warm hold window

export const PRE_ROLL_SAMPLES = (VOICE_SAMPLE_RATE * PRE_ROLL_MS) / 1000; // 2,400 samples
export const PRE_ROLL_BYTES = PRE_ROLL_SAMPLES * VOICE_BYTES_PER_SAMPLE; // 4,800 bytes
export const CHUNK_SAMPLES = (VOICE_SAMPLE_RATE * CHUNK_MS) / 1000; // 1,600 samples
export const CHUNK_BYTES = CHUNK_SAMPLES * VOICE_BYTES_PER_SAMPLE; // 3,200 bytes

/**
 * Fixed-capacity circular byte buffer aligned to 16-bit S16LE PCM samples.
 * Retains the most recent `capacityBytes` (default 4,800 bytes = 150ms @ 16kHz)
 * during the 15-second rapid follow-up warm window so quick re-presses never clip the first syllable.
 */
export class PcmRingBuffer {
  constructor(capacityBytes = PRE_ROLL_BYTES) {
    if (!Number.isInteger(capacityBytes) || capacityBytes <= 0 || capacityBytes % 2 !== 0) {
      throw new Error("pcm_ring_buffer_capacity_invalid");
    }
    this.capacityBytes = capacityBytes;
    this.storage = new Uint8Array(capacityBytes);
    this.writeCursor = 0;
    this.filledBytes = 0;
  }

  get size() {
    return this.filledBytes;
  }

  clear() {
    this.writeCursor = 0;
    this.filledBytes = 0;
    this.storage.fill(0);
  }

  write(chunk) {
    const view = chunk instanceof Uint8Array ? chunk : new Uint8Array(chunk);
    const alignedLength = view.byteLength - (view.byteLength % 2);
    if (alignedLength <= 0) return;

    if (alignedLength >= this.capacityBytes) {
      const tail = view.subarray(alignedLength - this.capacityBytes, alignedLength);
      this.storage.set(tail, 0);
      this.writeCursor = 0;
      this.filledBytes = this.capacityBytes;
      return;
    }

    const firstSpan = Math.min(alignedLength, this.capacityBytes - this.writeCursor);
    this.storage.set(view.subarray(0, firstSpan), this.writeCursor);
    const secondSpan = alignedLength - firstSpan;
    if (secondSpan > 0) {
      this.storage.set(view.subarray(firstSpan, alignedLength), 0);
    }
    this.writeCursor = (this.writeCursor + alignedLength) % this.capacityBytes;
    this.filledBytes = Math.min(this.capacityBytes, this.filledBytes + alignedLength);
  }

  drain() {
    if (this.filledBytes === 0) return new Uint8Array(0);
    const out = new Uint8Array(this.filledBytes);
    if (this.filledBytes < this.capacityBytes) {
      out.set(this.storage.subarray(0, this.filledBytes), 0);
    } else {
      const firstPart = this.capacityBytes - this.writeCursor;
      out.set(this.storage.subarray(this.writeCursor, this.capacityBytes), 0);
      if (this.writeCursor > 0) {
        out.set(this.storage.subarray(0, this.writeCursor), firstPart);
      }
    }
    this.writeCursor = 0;
    this.filledBytes = 0;
    return out;
  }
}

/**
 * Computes normalized 0..100 RMS loudness level from 16-bit signed little-endian PCM bytes.
 */
export function computePcmRms0To100(pcmBytes) {
  const bytes = pcmBytes instanceof Uint8Array ? pcmBytes : new Uint8Array(pcmBytes);
  const sampleCount = Math.floor(bytes.byteLength / 2);
  if (sampleCount === 0) return 0;
  const view = new DataView(bytes.buffer, bytes.byteOffset, sampleCount * 2);
  let sumSquares = 0;
  for (let i = 0; i < sampleCount; i += 1) {
    const sample = view.getInt16(i * 2, true) / 32768.0;
    sumSquares += sample * sample;
  }
  const rms = Math.sqrt(sumSquares / sampleCount);
  return Math.min(100, Math.max(0, Math.round(rms * 320)));
}

/**
 * Downsamples Float32 WebAudio frames to 16kHz mono 16-bit S16LE PCM bytes.
 */
export function downsampleFloat32ToInt16Pcm(inputSamples, inputSampleRate, targetSampleRate = VOICE_SAMPLE_RATE) {
  if (!inputSamples || inputSamples.length === 0) return new Uint8Array(0);
  if (inputSampleRate === targetSampleRate) {
    const out = new Uint8Array(inputSamples.length * 2);
    const view = new DataView(out.buffer);
    for (let i = 0; i < inputSamples.length; i += 1) {
      const clamped = Math.max(-1, Math.min(1, inputSamples[i]));
      view.setInt16(i * 2, clamped < 0 ? Math.round(clamped * 32768) : Math.round(clamped * 32767), true);
    }
    return out;
  }
  const ratio = inputSampleRate / targetSampleRate;
  const outLength = Math.floor(inputSamples.length / ratio);
  if (outLength <= 0) return new Uint8Array(0);
  const out = new Uint8Array(outLength * 2);
  const view = new DataView(out.buffer);
  let offsetResult = 0;
  let offsetBuffer = 0;
  while (offsetResult < outLength) {
    const nextOffsetBuffer = Math.min(inputSamples.length, Math.round((offsetResult + 1) * ratio));
    let accum = 0;
    let count = 0;
    for (let i = offsetBuffer; i < nextOffsetBuffer; i += 1) {
      accum += inputSamples[i];
      count += 1;
    }
    const sample = count > 0 ? accum / count : inputSamples[Math.min(offsetBuffer, inputSamples.length - 1)];
    const clamped = Math.max(-1, Math.min(1, sample));
    view.setInt16(
      offsetResult * 2,
      clamped < 0 ? Math.round(clamped * 32768) : Math.round(clamped * 32767),
      true,
    );
    offsetResult += 1;
    offsetBuffer = nextOffsetBuffer;
  }
  return out;
}

/**
 * Stateful 16kHz voice capture controller implementing the first-press + 15s short warm-hold lifecycle:
 * - Never opens mic on page mount (`idle` until first `start()`);
 * - `start(onPcmChunk, onLevel)`: cancels any 15s idle timer, triggers light haptic, drains 150ms pre-roll
 *   (when re-pressed within the 15s warm window), and emits 100ms (3,200B) ArrayBuffer chunks in strict order;
 * - `stop()`: flushes residual tail bytes, enters 15s `warmed` standby rolling 150ms pre-roll in memory,
 *   and schedules automatic `release()` + `onAutoRelease()` after `warmHoldMs` (15,000ms);
 * - `release()`: immediately cancels timers, clears buffers, and returns to `idle` (invoked on 15s timeout,
 *   drawer close / component unmount, page switch, or app backgrounding).
 */
export class VoiceStreamSession {
  constructor({
    preRollBytes = PRE_ROLL_BYTES,
    chunkBytes = CHUNK_BYTES,
    warmHoldMs = WARM_HOLD_MS,
    onHaptic,
    onAutoRelease,
    setTimer = (fn, ms) => setTimeout(fn, ms),
    clearTimer = (id) => clearTimeout(id),
  } = {}) {
    this.ringBuffer = new PcmRingBuffer(preRollBytes);
    this.chunkBytes = chunkBytes;
    this.warmHoldMs = warmHoldMs;
    this.onHaptic = typeof onHaptic === "function" ? onHaptic : () => {};
    this.onAutoRelease = typeof onAutoRelease === "function" ? onAutoRelease : null;
    this.setTimer = setTimer;
    this.clearTimer = clearTimer;
    this.state = "idle"; // 'idle' | 'warmed' | 'streaming'
    this.pendingBuffer = new Uint8Array(0);
    this.onPcmChunk = null;
    this.onLevel = null;
    this.warmHoldTimer = null;
  }

  #cancelWarmHoldTimer() {
    if (this.warmHoldTimer !== null) {
      this.clearTimer(this.warmHoldTimer);
      this.warmHoldTimer = null;
    }
  }

  #scheduleWarmHoldExpiry() {
    this.#cancelWarmHoldTimer();
    if (!(this.warmHoldMs > 0)) {
      this.release();
      this.onAutoRelease?.();
      return;
    }
    this.warmHoldTimer = this.setTimer(() => {
      this.warmHoldTimer = null;
      if (this.state !== "streaming") {
        this.release();
        this.onAutoRelease?.();
      }
    }, this.warmHoldMs);
    this.warmHoldTimer?.unref?.();
  }

  start(onPcmChunk, onLevel) {
    if (typeof onPcmChunk !== "function") {
      throw new Error("voice_on_pcm_chunk_required");
    }
    this.#cancelWarmHoldTimer();
    this.onHaptic("light");
    this.onPcmChunk = onPcmChunk;
    this.onLevel = typeof onLevel === "function" ? onLevel : null;
    const preRoll = this.state === "warmed" ? this.ringBuffer.drain() : new Uint8Array(0);
    this.ringBuffer.clear();
    this.pendingBuffer = preRoll;
    this.state = "streaming";
    this.#emitFullChunks();
  }

  feedPcm(pcmBytes) {
    const view = pcmBytes instanceof Uint8Array ? pcmBytes : new Uint8Array(pcmBytes);
    const alignedLength = view.byteLength - (view.byteLength % 2);
    if (alignedLength <= 0) return;
    const slice = alignedLength === view.byteLength ? view : view.subarray(0, alignedLength);

    if (this.state === "warmed") {
      this.ringBuffer.write(slice);
      return;
    }
    if (this.state === "streaming") {
      const merged = new Uint8Array(this.pendingBuffer.byteLength + slice.byteLength);
      merged.set(this.pendingBuffer, 0);
      merged.set(slice, this.pendingBuffer.byteLength);
      this.pendingBuffer = merged;
      this.#emitFullChunks();
    }
  }

  stop() {
    if (this.state !== "streaming") return;
    this.onHaptic("medium");
    this.#emitFullChunks();
    if (this.pendingBuffer.byteLength > 0 && this.onPcmChunk) {
      const tail = this.pendingBuffer.slice();
      const rms = computePcmRms0To100(tail);
      this.pendingBuffer = new Uint8Array(0);
      this.onPcmChunk(tail.buffer);
      if (this.onLevel) this.onLevel(rms);
    } else {
      this.pendingBuffer = new Uint8Array(0);
    }
    this.onPcmChunk = null;
    this.onLevel = null;
    this.ringBuffer.clear();
    this.state = "warmed";
    this.#scheduleWarmHoldExpiry();
  }

  release() {
    this.#cancelWarmHoldTimer();
    this.pendingBuffer = new Uint8Array(0);
    this.ringBuffer.clear();
    this.onPcmChunk = null;
    this.onLevel = null;
    this.state = "idle";
  }

  #emitFullChunks() {
    while (this.pendingBuffer.byteLength >= this.chunkBytes) {
      const chunk = this.pendingBuffer.slice(0, this.chunkBytes);
      this.pendingBuffer = this.pendingBuffer.slice(this.chunkBytes);
      const rms = computePcmRms0To100(chunk);
      if (this.onPcmChunk) {
        this.onPcmChunk(chunk.buffer);
      }
      if (this.onLevel) {
        this.onLevel(rms);
      }
    }
  }
}
