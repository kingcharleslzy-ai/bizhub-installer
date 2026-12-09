import assert from "node:assert/strict";
import test from "node:test";
import { bindHoldToTalkButton } from "../src/hold-to-talk.js";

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
