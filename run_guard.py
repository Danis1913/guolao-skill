import os
import signal
import time
from typing import Callable, Optional


class RunGuard:
    def __init__(
        self,
        max_seconds: Optional[int] = None,
        on_stop: Optional[Callable[[], None]] = None,
    ) -> None:
        env_sec = os.getenv("MAX_RUNTIME_SEC", "").strip()
        if max_seconds is not None:
            self.max_seconds = max_seconds
        elif env_sec.isdigit() and int(env_sec) > 0:
            self.max_seconds = int(env_sec)
        else:
            self.max_seconds = 420

        self.deadline = time.monotonic() + self.max_seconds
        self.stopped = False
        self.on_stop = on_stop
        self._saved = False

        signal.signal(signal.SIGINT, self._on_signal)
        signal.signal(signal.SIGTERM, self._on_signal)

    def _on_signal(self, _signum: int, _frame) -> None:
        self.stopped = True
        self.save_once()

    def should_stop(self) -> bool:
        if self.stopped or time.monotonic() >= self.deadline:
            self.stopped = True
            self.save_once()
            return True
        return False

    def save_once(self) -> None:
        if self._saved:
            return
        self._saved = True
        if self.on_stop is not None:
            self.on_stop()
