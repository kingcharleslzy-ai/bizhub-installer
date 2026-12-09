/**
 * Binds press-and-hold voice capture to a mounted button element without replacing its DOM node.
 * Guarantees release detection even when the user's finger slides outside the button before lifting
 * via `setPointerCapture` plus one-shot `window` (`pointerup`, `pointercancel`, `blur`) and
 * `document` (`visibilitychange`) listeners.
 */
export function bindHoldToTalkButton(
  buttonEl,
  {
    win = globalThis.window,
    doc = win?.document ?? globalThis.document,
    onPressStart,
    onPressMove,
    onPressEnd,
  } = {},
) {
  if (!buttonEl || typeof buttonEl.addEventListener !== "function") {
    throw new Error("hold_to_talk_button_invalid");
  }

  let holding = false;
  let activePointerId = null;

  function removeGlobalReleaseListeners() {
    if (win && typeof win.removeEventListener === "function") {
      win.removeEventListener("pointermove", handlePointerMove, true);
      win.removeEventListener("pointerup", handlePointerRelease, true);
      win.removeEventListener("pointercancel", handlePointerRelease, true);
      win.removeEventListener("blur", handleWindowBlur);
    }
    if (doc && typeof doc.removeEventListener === "function") {
      doc.removeEventListener("visibilitychange", handleVisibilityChange);
    }
  }

  function finishHold(event) {
    if (!holding) return;
    const pointerToRelease = activePointerId;
    holding = false;
    activePointerId = null;
    removeGlobalReleaseListeners();
    if (pointerToRelease !== null && typeof buttonEl.releasePointerCapture === "function") {
      try {
        buttonEl.releasePointerCapture(pointerToRelease);
      } catch {
        // Ignore if capture was already implicitly released by the browser
      }
    }
    onPressEnd?.(event);
  }

  function handlePointerRelease(event) {
    if (!holding) return;
    if (
      activePointerId !== null
      && event?.pointerId !== undefined
      && event.pointerId !== activePointerId
    ) {
      return;
    }
    event?.preventDefault?.();
    finishHold(event);
  }

  function handlePointerMove(event) {
    if (!holding) return;
    if (
      activePointerId !== null
      && event?.pointerId !== undefined
      && event.pointerId !== activePointerId
    ) {
      return;
    }
    onPressMove?.(event);
  }

  function handleWindowBlur(event) {
    finishHold(event);
  }

  function handleVisibilityChange(event) {
    if (!doc || doc.visibilityState === "hidden" || doc.hidden === true) {
      finishHold(event);
    }
  }

  function handlePointerDown(event) {
    if (typeof event?.button === "number" && event.button !== 0) {
      return;
    }
    event?.preventDefault?.();
    if (holding) return;

    holding = true;
    activePointerId = event?.pointerId ?? null;

    if (activePointerId !== null && typeof buttonEl.setPointerCapture === "function") {
      try {
        buttonEl.setPointerCapture(activePointerId);
      } catch {
        // Synthetic or unsupported pointerId
      }
    }

    if (win && typeof win.addEventListener === "function") {
      win.addEventListener("pointermove", handlePointerMove, true);
      win.addEventListener("pointerup", handlePointerRelease, true);
      win.addEventListener("pointercancel", handlePointerRelease, true);
      win.addEventListener("blur", handleWindowBlur);
    }
    if (doc && typeof doc.addEventListener === "function") {
      doc.addEventListener("visibilitychange", handleVisibilityChange);
    }

    onPressStart?.(event, () => holding);
  }

  buttonEl.addEventListener("pointerdown", handlePointerDown);

  return {
    isHolding() {
      return holding;
    },
    dispose() {
      buttonEl.removeEventListener("pointerdown", handlePointerDown);
      finishHold(null);
    },
  };
}
