import assert from "node:assert/strict";
import test from "node:test";
import {
  CHUNK_BYTES,
  CHUNK_SAMPLES,
  PRE_ROLL_BYTES,
  PRE_ROLL_SAMPLES,
  VOICE_SAMPLE_RATE,
  WARM_HOLD_MS,
  PcmRingBuffer,
  VoiceStreamSession,
  computePcmRms0To100,
  downsampleFloat32ToInt16Pcm,
} from "../src/voice-ring-buffer.js";

function makeSequentialInt16Bytes(sampleValues) {
  const bytes = new Uint8Array(sampleValues.length * 2);
  const view = new DataView(bytes.buffer);
  for (let i = 0; i < sampleValues.length; i += 1) {
    view.setInt16(i * 2, sampleValues[i], true);
  }
  return bytes;
}

function readInt16Samples(byteBuffer) {
  const bytes = byteBuffer instanceof Uint8Array ? byteBuffer : new Uint8Array(byteBuffer);
  const count = Math.floor(bytes.byteLength / 2);
  const view = new DataView(bytes.buffer, bytes.byteOffset, count * 2);
  const out = [];
  for (let i = 0; i < count; i += 1) {
    out.push(view.getInt16(i * 2, true));
  }
  return out;
}

test("enforces exact 16kHz 1ch S16LE 150ms pre-roll, 100ms chunk, and 15s short warm-hold constants", () => {
  assert.equal(VOICE_SAMPLE_RATE, 16_000);
  assert.equal(PRE_ROLL_SAMPLES, 2_400);
  assert.equal(PRE_ROLL_BYTES, 4_800);
  assert.equal(CHUNK_SAMPLES, 1_600);
  assert.equal(CHUNK_BYTES, 3_200);
  assert.equal(WARM_HOLD_MS, 15_000);
});

test("ring buffer wraps cleanly and retains exact chronological 150ms tail", () => {
  const ring = new PcmRingBuffer(PRE_ROLL_BYTES);
  let nextSample = 1;
  for (let step = 0; step < 16; step += 1) {
    const sliceSamples = Array.from({ length: 320 }, () => {
      const val = nextSample;
      nextSample += 1;
      return val;
    });
    ring.write(makeSequentialInt16Bytes(sliceSamples));
  }
  assert.equal(ring.size, 4_800);
  const drained = readInt16Samples(ring.drain());
  assert.equal(drained.length, 2_400);
  assert.equal(drained[0], 2_721);
  assert.equal(drained[2_399], 5_120);
  for (let i = 1; i < drained.length; i += 1) {
    assert.equal(drained[i], drained[i - 1] + 1);
  }
  assert.equal(ring.size, 0);
});

test("activates only on first press, holds warm 150ms pre-roll for 15s rapid re-press, and auto-releases at 15s", () => {
  const haptics = [];
  let autoReleaseCalls = 0;
  let scheduledCallback = null;
  let scheduledMs = 0;
  let clearedCount = 0;

  const session = new VoiceStreamSession({
    onHaptic: (style) => haptics.push(style),
    onAutoRelease: () => {
      autoReleaseCalls += 1;
    },
    setTimer: (fn, ms) => {
      scheduledCallback = fn;
      scheduledMs = ms;
      return 101;
    },
    clearTimer: () => {
      clearedCount += 1;
      scheduledCallback = null;
    },
  });

  // 0. Before first press: strictly idle, feeding PCM is ignored (mic never opens on mount)
  assert.equal(session.state, "idle");
  assert.equal(typeof session.warmup, "undefined");
  session.feedPcm(makeSequentialInt16Bytes([1, 2, 3, 4]));
  assert.equal(session.ringBuffer.size, 0);

  // 1. First press: cold activation -> streaming, strict FIFO chunk order + tail flush on stop
  const firstRunChunks = [];
  session.start((chunk) => firstRunChunks.push(new Uint8Array(chunk)));
  assert.equal(session.state, "streaming");
  assert.deepEqual(haptics, ["light"]);

  // Feed 2,000 samples (4,000B = 1 full 3,200B chunk + 800B tail)
  const firstSamples = Array.from({ length: 2_000 }, (_, i) => i + 1);
  session.feedPcm(makeSequentialInt16Bytes(firstSamples));
  assert.equal(firstRunChunks.length, 1);
  assert.equal(firstRunChunks[0].byteLength, 3_200);

  session.stop();
  assert.equal(firstRunChunks.length, 2);
  assert.equal(firstRunChunks[1].byteLength, 800);
  assert.equal(session.state, "warmed");
  assert.equal(scheduledMs, 15_000);
  assert.equal(typeof scheduledCallback, "function");

  // 2. Within 15s warm window: feed 300ms (4,800 samples: 1..4800), then rapid re-press!
  for (let batch = 0; batch < 15; batch += 1) {
    const startVal = batch * 320 + 1;
    const samples = Array.from({ length: 320 }, (_, idx) => startVal + idx);
    session.feedPcm(makeSequentialInt16Bytes(samples));
  }

  const secondRunChunks = [];
  const secondRunLevels = [];
  session.start(
    (chunk) => {
      assert.ok(chunk instanceof ArrayBuffer);
      secondRunChunks.push(new Uint8Array(chunk));
    },
    (rms) => secondRunLevels.push(rms),
  );
  // Pending 15s timer was cancelled upon re-press, and first 100ms (3,200B) of 150ms pre-roll flushed immediately
  assert.equal(clearedCount, 1);
  assert.equal(scheduledCallback, null);
  assert.equal(secondRunChunks.length, 1);
  assert.equal(secondRunChunks[0].byteLength, 3_200);

  // Feed 180ms live speech (2,880 samples: 4801..7680) -> strictly ordered contiguous samples 2401..7680
  for (let batch = 0; batch < 9; batch += 1) {
    const startVal = 4_800 + batch * 320 + 1;
    const samples = Array.from({ length: 320 }, (_, idx) => startVal + idx);
    session.feedPcm(makeSequentialInt16Bytes(samples));
  }
  session.stop();
  assert.equal(secondRunChunks.length, 4);
  assert.equal(secondRunChunks[3].byteLength, 960);

  const allBytes = new Uint8Array(secondRunChunks.reduce((sum, c) => sum + c.byteLength, 0));
  let offset = 0;
  for (const c of secondRunChunks) {
    allBytes.set(c, offset);
    offset += c.byteLength;
  }
  const allSamples = readInt16Samples(allBytes);
  assert.equal(allSamples.length, 5_280);
  assert.equal(allSamples[0], 2_401, "Zero first-syllable loss from 150ms warm pre-roll");
  assert.equal(allSamples[5_279], 7_680, "Zero tail loss and zero chunk reordering");
  for (let i = 1; i < allSamples.length; i += 1) {
    assert.equal(allSamples[i], allSamples[i - 1] + 1);
  }
  assert.equal(secondRunLevels.length, 4);

  // 3. Fire the 15-second idle timer -> must immediately release to idle and tear down hardware
  assert.equal(session.state, "warmed");
  assert.equal(typeof scheduledCallback, "function");
  scheduledCallback();
  assert.equal(session.state, "idle");
  assert.equal(session.ringBuffer.size, 0);
  assert.equal(autoReleaseCalls, 1);
});

test("computes RMS 0..100 and downsamples 48kHz Float32 to 16kHz S16LE", () => {
  assert.equal(computePcmRms0To100(new Uint8Array(640)), 0);
  const loud = makeSequentialInt16Bytes(new Array(400).fill(12_000));
  const loudRms = computePcmRms0To100(loud);
  assert.ok(loudRms >= 90 && loudRms <= 100);

  const float48k = new Float32Array(480).fill(0.5);
  const pcm16k = downsampleFloat32ToInt16Pcm(float48k, 48_000, 16_000);
  assert.equal(pcm16k.byteLength, 320);
  const decoded = readInt16Samples(pcm16k);
  assert.equal(decoded.length, 160);
  assert.ok(Math.abs(decoded[0] - 16_384) <= 2);
});
