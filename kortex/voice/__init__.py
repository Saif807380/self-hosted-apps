"""Voice (PRD FR-5): push-to-talk transcription (listen.py) and spoken replies (speak.py).

The models are big (Parakeet about 1.2 GB in memory, Kokoro about 0.3 GB), so each
loads on first use and is dropped again after IDLE_SECONDS unused.
"""

import asyncio
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Generic, TypeVar

MODELS = Path.home() / ".local/share/kortex/models"
IDLE_SECONDS = 600

T = TypeVar("T")


class Lazy(Generic[T]):
    """A model loaded (in a thread) on first use and dropped after IDLE_SECONDS unused."""

    def __init__(self, load: Callable[[], T], idle_seconds: float = IDLE_SECONDS) -> None:
        self._load = load
        self._idle_seconds = idle_seconds
        self._value: T | None = None
        self._lock = asyncio.Lock()
        self._used = 0.0

    async def get(self) -> T:
        async with self._lock:
            if self._value is None:
                self._value = await asyncio.to_thread(self._load)
            self._used = time.monotonic()
            return self._value

    @property
    def loaded(self) -> bool:
        return self._value is not None

    def drop_if_idle(self) -> None:
        if self._value is not None and time.monotonic() - self._used > self._idle_seconds:
            self._value = None


async def drop_idle(models: Sequence[Lazy], every: float = 60) -> None:
    """Runs until cancelled, dropping models unused for IDLE_SECONDS."""
    while True:
        await asyncio.sleep(every)
        for model in models:
            model.drop_if_idle()
