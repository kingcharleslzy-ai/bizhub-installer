import assert from "node:assert/strict";
import test from "node:test";
import {
  CHUNK_BYTES,
  CHUNK_SAMPLES,
  PRE_ROLL_BYTES,
  PRE_ROLL_SAMPLES,
  VOICE_SAMPLE_RATE,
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

test("enforces exact 16kHz 1ch S16LE 150ms pre-roll and 100ms chunk constants", () => {
  assert.equal(VOICE_SAMPLE_RATE, 16_000);
  assert.equal(PRE_ROLL_SAMPLES, 2_400);
  assert.equal(PRE_ROLL_BYTES, 4_800);
  assert.equal(CHUNK_SAMPLES, 1_600);
  assert.equal(CHUNK_BYTES, 3_200);
});

test("ring buffer wraps cleanly and retains exact chronological 150ms tail", () => {
  const ring = new PcmRingBuffer(PRE_ROLL_BYTES);
  // Write 5,000 samples (10,000 bytes > 4,800 bytes) in 320-sample (20ms = 640B) slices
  let nextSample = 1;
  for (let step = 0; step < 16; step += 1) {
    const sliceSamples = Array.from({ length: 320 }, () => {
      const val = nextSample;
      nextSample += 1;
      return val;
    });
    ring.write(makeSequentialInt16Bytes(sliceSamples));
  }
  // Total written = 5,120 samples. Ring capacity = 2,400 samples -> must hold 2721..5120 in exact order!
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

test("VoiceStreamSession preserves 100% of 150ms pre-roll opening word and flushes tail frame on stop", () => {
  const haptics = [];
  const session = new VoiceStreamSession({
    onHaptic: (style) => haptics.push(style),
  });

  // 1. Warmup and feed 300ms (4,800 samples) before user presses hold-to-talk
  // The last 150ms (samples 2401..4800) represents the opening syllable spoken right as finger touches button
  assert.deepEqual(session.warmup(), { ok: true });
  for (let batch = 0; batch < 15; batch += 1) {
    const startVal = batch * 320 + 1;
    const samples = Array.from({ length: 320 }, (_, idx) => startVal + idx);
    session.feedPcm(makeSequentialInt16Bytes(samples));
  }

  const emittedChunks = [];
  const emittedLevels = [];

  // 2. Press hold-to-talk: must trigger light haptic and immediately flush first 100ms (3,200B) of pre-roll
  session.start(
    (chunk) => {
      assert.ok(chunk instanceof ArrayBuffer);
      emittedChunks.push(new Uint8Array(chunk));
    },
    (rms) => emittedLevels.push(rms),
  );
  assert.deepEqual(haptics, ["light"]);
  assert.equal(emittedChunks.length, 1, "First 100ms of 150ms pre-roll emitted immediately on start()");
  assert.equal(emittedChunks[0].byteLength, 3_200);

  // 3. Feed 180ms of live speech (2,880 samples: 4801..7680)
  // Combined with remaining 50ms (800 samples) of pre-roll = 3,680 samples = two 1,600-sample chunks + 480-sample tail
  for (let batch = 0; batch < 9; batch += 1) {
    const startVal = 4_800 + batch * 320 + 1;
    const samples = Array.from({ length: 320 }, (_, idx) => startVal + idx);
    session.feedPcm(makeSequentialInt16Bytes(samples));
  }
  assert.equal(emittedChunks.length, 3);
  assert.equal(emittedChunks[1].byteLength, 3_200);
  assert.equal(emittedChunks[2].byteLength, 3_200);

  // 4. Release button: stop() triggers medium haptic, flushes 480-sample (960-byte) tail, returns to warmed
  session.stop();
  assert.deepEqual(haptics, ["light", "medium"]);
  assert.equal(emittedChunks.length, 4);
  assert.equal(emittedChunks[3].byteLength, 960);
  assert.equal(session.state, "warmed");

  // 5. Verify zero sample loss from sample 2401 (t - 150ms) to 7680 (t_stop) = 5,280 contiguous samples
  const allBytes = new Uint8Array(emittedChunks.reduce((sum, c) => sum + c.byteLength, 0));
  let offset = 0;
  for (const c of emittedChunks) {
    allBytes.set(c, offset);
    offset += c.byteLength;
  }
  const allSamples = readInt16Samples(allBytes);
  assert.equal(allSamples.length, 5_280);
  assert.equal(allSamples[0], 2_401, "Zero first-word samples lost from t - 150ms");
  assert.equal(allSamples[5_279], 7_680, "Zero tail samples lost at t_stop");
  for (let i = 1; i < allSamples.length; i += 1) {
    assert.equal(allSamples[i], allSamples[i - 1] + 1);
  }
  assert.equal(emittedLevels.length, 4);
  for (const lvl of emittedLevels) {
    assert.ok(lvl >= 0 && lvl <= 100);
  }

  // 6. Backgrounding / release tears down cleanly to idle
  session.release();
  assert.equal(session.state, "idle");
  assert.equal(session.ringBuffer.size, 0);
});

test("computes RMS 0..100 and downsamples 48kHz Float32 to 16kHz S16LE", () => {
  assert.equal(computePcmRms0To100(new Uint8Array(640)), 0);
  const loud = makeSequentialInt16Bytes(new Array(400).fill(12_000));
  const loudRms = computePcmRms0To100(loud);
  assert.ok(loudRms >= 90 && loudRms <= 100);

  const float48k = new Float32Array(480).fill(0.5); // 10ms @ 48kHz -> 160 samples (320 bytes) @ 16kHz
  const pcm16k = downsampleFloat32ToInt16Pcm(float48k, 48_000, 16_000);
  assert.equal(pcm16k.byteLength, 320);
  const decoded = readInt16Samples(pcm16k);
  assert.equal(decoded.length, 160);
  assert.ok(Math.abs(decoded[0] - 16_384) <= 2);
});
