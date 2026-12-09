from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/runtime"))

from bizhub.login_throttle import FORGET_AFTER_SECONDS, MAX_DELAY_SECONDS, LoginThrottle  # noqa: E402


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_backoff_doubles_after_free_failures_and_caps() -> None:
    clock = Clock()
    throttle = LoginThrottle(clock)
    key = throttle.key("203.0.113.9", "Admin")
    for _ in range(4):
        throttle.failed(key)
        assert throttle.retry_after(key) == 0
    waits = []
    for _ in range(14):
        throttle.failed(key)
        waits.append(throttle.retry_after(key))
    assert waits[:4] == [1, 2, 4, 8]
    assert waits[-1] == MAX_DELAY_SECONDS
    clock.now += MAX_DELAY_SECONDS
    assert throttle.retry_after(key) == 0


def test_success_clears_and_keys_are_separate() -> None:
    clock = Clock()
    throttle = LoginThrottle(clock)
    blocked = throttle.key("203.0.113.9", "admin")
    other_user = throttle.key("203.0.113.9", "someone")
    other_client = throttle.key("198.51.100.4", "admin")
    for _ in range(6):
        throttle.failed(blocked)
    assert throttle.retry_after(blocked) > 0
    assert throttle.retry_after(other_user) == 0
    assert throttle.retry_after(other_client) == 0
    assert throttle.key("203.0.113.9", " ADMIN ") == blocked
    throttle.succeeded(blocked)
    assert throttle.retry_after(blocked) == 0


def test_failures_are_forgotten_after_quiet_hour() -> None:
    clock = Clock()
    throttle = LoginThrottle(clock)
    key = throttle.key(None, "admin")
    for _ in range(6):
        throttle.failed(key)
    clock.now += FORGET_AFTER_SECONDS + 1
    assert throttle.retry_after(key) == 0
    throttle.failed(key)
    assert throttle.retry_after(key) == 0
