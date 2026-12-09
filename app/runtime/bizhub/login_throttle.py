"""管理员登录失败退避（#54 第 1 点）。

为什么：公开运行时只有一个管理员口令，原来 `POST /api/auth/login` 输错多少次都照样验，
按 Caddy 示例直接上公网就能无限猜。这里按（来源地址, 用户名）记连续失败：前几次照常验，
之后每多错一次要等的时间翻倍（封顶 15 分钟），等待期内直接回 429 和 Retry-After，不再验口令。
登录成功清零。只在本进程内存里记，重启归零，够挡在线猜口令。

来源地址取连接的对端地址，不读 X-Forwarded-For（那个头谁都能伪造）。放在反向代理后面时
对端都是代理，退避就按用户名一起算；代理前面仍应按 SECURITY.md 加访问控制。
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable

FREE_FAILURES = 5
MAX_DELAY_SECONDS = 15 * 60
FORGET_AFTER_SECONDS = 60 * 60
MAX_TRACKED = 10_000


class LoginThrottle:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        # key -> (连续失败次数, 最后一次失败时刻, 下次允许尝试的时刻)
        self._failures: dict[tuple[str, str], tuple[int, float, float]] = {}

    @staticmethod
    def key(client: str | None, username: str) -> tuple[str, str]:
        return (client or "unknown", username.strip().casefold())

    def retry_after(self, key: tuple[str, str]) -> int:
        """还要等几秒才能再试；0 表示现在可以验口令。"""

        with self._lock:
            entry = self._failures.get(key)
            if entry is None:
                return 0
            now = self._clock()
            if now - entry[1] > FORGET_AFTER_SECONDS:
                del self._failures[key]
                return 0
            return max(0, math.ceil(entry[2] - now))

    def failed(self, key: tuple[str, str]) -> None:
        with self._lock:
            now = self._clock()
            count, last, _ = self._failures.get(key, (0, now, now))
            if now - last > FORGET_AFTER_SECONDS:
                count = 0
            count += 1
            over = count - FREE_FAILURES
            delay = 0 if over < 0 else min(2**over, MAX_DELAY_SECONDS)
            self._failures[key] = (count, now, now + delay)
            if len(self._failures) > MAX_TRACKED:
                self._prune(now)

    def succeeded(self, key: tuple[str, str]) -> None:
        with self._lock:
            self._failures.pop(key, None)

    def _prune(self, now: float) -> None:
        stale = [key for key, (_, last, _) in self._failures.items() if now - last > FORGET_AFTER_SECONDS]
        for key in stale:
            del self._failures[key]
        if len(self._failures) > MAX_TRACKED:
            # 还是太多（换着地址狂试）：丢掉最早的一半，宁可少记也不让内存涨下去。
            oldest = sorted(self._failures, key=lambda item: self._failures[item][1])
            for key in oldest[: len(oldest) // 2]:
                del self._failures[key]
