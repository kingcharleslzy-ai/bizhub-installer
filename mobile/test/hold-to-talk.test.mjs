import assert from "node:assert/strict";
import test from "node:test";
import { bindHoldToTalkButton } from "../src/hold-to-talk.js";
import { createVoiceHoldActions } from "../www/shell-app.js";

function createFakeEventTarget(extra = {}) {
  const listeners = new Map();
  return {
    ...extra,
    addEventListener(type, fn, options) {
      const capture = Boolean(typeof options === "boolean" ? options : options?.capture);
      const key = `${type}:${capture ? "capture" : "bubble"}`;
      if (!listeners.has(key)) listeners.set(key, new Set());
      listeners.get(key).add(fn);
    },
    removeEventListener(type, fn, options) {
      const capture = Boolean(typeof options === "boolean" ? options : options?.capture);
      const key = `${type}:${capture ? "capture" : "bubble"}`;
      listeners.get(key)?.delete(fn);
    },
    dispatch(type, event = {}, capture = false) {
      const key = `${type}:${capture ? "capture" : "bubble"}`;
      for (const fn of [...(listeners.get(key) || [])]) {
        fn(event);
      }
    },
    listenerCount(type, capture = false) {
      const key = `${type}:${capture ? "capture" : "bubble"}`;
      return listeners.get(key)?.size ?? 0;
    },
  };
}

test("hold-to-talk preserves button DOM, captures pointer, and stops reliably when released outside button on window", () => {
  const capturedPointers = [];
  const releasedPointers = [];
  const fakeButton = createFakeEventTarget({
    id: "voice-hold-btn",
    setPointerCapture(id) {
      capturedPointers.push(id);
    },
    releasePointerCapture(id) {
      releasedPointers.push(id);
    },
  });
  const fakeDoc = createFakeEventTarget({ visibilityState: "visible" });
  const fakeWin = createFakeEventTarget({ document: fakeDoc });

  let startCalls = 0;
  let stopCalls = 0;

  const controller = bindHoldToTalkButton(fakeButton, {
    win: fakeWin,
    doc: fakeDoc,
    onPressStart: () => {
      startCalls += 1;
    },
    onPressEnd: () => {
      stopCalls += 1;
    },
  });

  // 1. User presses down on button (pointerId = 11)
  fakeButton.dispatch("pointerdown", { pointerId: 11, button: 0, preventDefault() {} });
  assert.equal(controller.isHolding(), true);
  assert.equal(startCalls, 1);
  assert.equal(stopCalls, 0);
  assert.deepEqual(capturedPointers, [11]);
  assert.equal(fakeWin.listenerCount("pointerup", true), 1);

  // 2. Unrelated second finger lift (pointerId = 99) must NOT prematurely stop the held finger
  fakeWin.dispatch("pointerup", { pointerId: 99, preventDefault() {} }, true);
  assert.equal(controller.isHolding(), true);
  assert.equal(stopCalls, 0);

  // 3. User slides finger completely outside the button and releases -> window receives capture-phase pointerup(11)
  fakeWin.dispatch("pointerup", { pointerId: 11, preventDefault() {} }, true);
  assert.equal(controller.isHolding(), false);
  assert.equal(stopCalls, 1, "Releasing finger outside button must stop recording");
  assert.deepEqual(releasedPointers, [11]);
  assert.equal(fakeWin.listenerCount("pointerup", true), 0, "Global listeners cleaned up after release");

  // 4. Press again and verify document hidden / backgrounding also stops immediately
  fakeButton.dispatch("pointerdown", { pointerId: 12, button: 0, preventDefault() {} });
  assert.equal(controller.isHolding(), true);
  assert.equal(startCalls, 2);
  fakeDoc.visibilityState = "hidden";
  fakeDoc.dispatch("visibilitychange", {});
  assert.equal(controller.isHolding(), false);
  assert.equal(stopCalls, 2);

  controller.dispose();
});

test("hold-to-talk notifies async voice.start caller via isHolding() when user taps and releases before start resolves", async () => {
  const fakeButton = createFakeEventTarget();
  const fakeDoc = createFakeEventTarget({ visibilityState: "visible" });
  const fakeWin = createFakeEventTarget({ document: fakeDoc });

  let resolveAsyncStart;
  const asyncVoiceStart = () => new Promise((resolve) => {
    resolveAsyncStart = resolve;
  });

  let voiceStopped = false;
  bindHoldToTalkButton(fakeButton, {
    win: fakeWin,
    doc: fakeDoc,
    onPressStart: async (_ev, isStillHolding) => {
      await asyncVoiceStart();
      if (!isStillHolding()) {
        voiceStopped = true;
      }
    },
    onPressEnd: () => {},
  });

  fakeButton.dispatch("pointerdown", { pointerId: 5, button: 0 });
  // Quick release before async start resolves
  fakeWin.dispatch("pointerup", { pointerId: 5 }, true);
  resolveAsyncStart();
  await Promise.resolve();
  await Promise.resolve();

  assert.equal(voiceStopped, true, "Quick tap-and-release during async mic startup must immediately stop capture");
});

test("shell-app voiceHoldToken + voiceStartPending unconditionally calls bridge.voice.stop() when released before delayed start() resolves", async () => {
  const fakeButton = createFakeEventTarget();
  const fakeDoc = createFakeEventTarget({ visibilityState: "visible" });
  const fakeWin = createFakeEventTarget({ document: fakeDoc });

  const state = {
    voiceWarmStandby: false,
    voiceRecording: false,
    voiceCancelArmed: false,
    voiceStartY: null,
    voiceRms: 0,
    voiceChunkCount: 0,
    voiceByteCount: 0,
    voiceNotice: "",
  };

  let resolvePendingStart;
  let startCallCount = 0;
  let stopCallCount = 0;
  let nativeRecorderStreaming = false;
  const completedUtterances = [];

  const fakeBridge = {
    haptic() {},
    voice: {
      start() {
        startCallCount += 1;
        return new Promise((resolve) => {
          resolvePendingStart = () => {
            nativeRecorderStreaming = true;
            resolve();
          };
        });
      },
      async stop() {
        stopCallCount += 1;
        nativeRecorderStreaming = false;
      },
      async release() {
        nativeRecorderStreaming = false;
      },
    },
  };

  const actions = createVoiceHoldActions({
    state,
    bridge: fakeBridge,
    onUpdateVoiceDom: () => {},
    onVoiceCompleted: (sec) => completedUtterances.push(sec),
    setTimer: () => 1,
    clearTimer: () => {},
  });

  const controller = bindHoldToTalkButton(fakeButton, {
    win: fakeWin,
    doc: fakeDoc,
    onPressStart: (ev, isHolding) => {
      void actions.startVoiceHold(ev, isHolding);
    },
    onPressEnd: () => {
      void actions.stopVoiceHold();
    },
  });

  // 1. User presses down -> start() is delayed (e.g. microphone permission dialog open)
  fakeButton.dispatch("pointerdown", { pointerId: 21, button: 0, clientY: 600 });
  assert.equal(startCallCount, 1);
  assert.equal(state.voiceRecording, true);
  assert.equal(actions.getStateSnapshot().voiceStartPending, true);

  // 2. User releases finger BEFORE start() resolves -> UI immediately returns to unrecorded state
  fakeWin.dispatch("pointerup", { pointerId: 21 }, true);
  await Promise.resolve();
  assert.equal(state.voiceRecording, false, "UI must immediately exit recording state upon finger release");
  assert.equal(stopCallCount, 0, "Native stop() not called before start() resolves");
  assert.equal(completedUtterances.length, 0, "Must not emit a fake spoken message before capture started");

  // 3. Delayed start() resolves (e.g. permission granted after finger already lifted) -> MUST unconditionally call voice.stop()!
  resolvePendingStart();
  await new Promise((r) => setTimeout(r, 0));

  assert.equal(stopCallCount, 1, "bridge.voice.stop() MUST be called unconditionally when delayed start() finishes after release");
  assert.equal(nativeRecorderStreaming, false, "Native recorder must NOT remain streaming");
  assert.equal(state.voiceRecording, false, "UI must remain in unrecorded state");
  assert.equal(actions.getStateSnapshot().voiceStartPending, false);
  assert.equal(completedUtterances.length, 0);

  // 4. Subsequent normal press-and-hold works cleanly
  fakeButton.dispatch("pointerdown", { pointerId: 22, button: 0, clientY: 600 });
  assert.equal(startCallCount, 2);
  resolvePendingStart();
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(nativeRecorderStreaming, true);
  assert.equal(state.voiceRecording, true);

  fakeWin.dispatch("pointerup", { pointerId: 22 }, true);
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(stopCallCount, 2);
  assert.equal(nativeRecorderStreaming, false);
  assert.equal(state.voiceRecording, false);
  assert.equal(completedUtterances.length, 1);

  controller.dispose();
});
