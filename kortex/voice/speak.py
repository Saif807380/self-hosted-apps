"""Spoken replies (PRD FR-5.3): the reply is cut into sentences as it streams, each is
turned into speech with Kokoro (kokoro-onnx, int8) and played through PipeWire as soon
as it's ready, so the first sentence plays while the rest is still being written.

kokoro-onnx turns text into sounds with espeak, so it says any word, names included.
(sherpa-onnx's own Kokoro skips words missing from its word list.) Playback uses
`pw-play` with a fixed argument list (no shell); stop() kills it at once.
"""

import asyncio
import logging
import os
import re
import time
from collections.abc import Callable, Sequence

import numpy

from . import MODELS, Lazy

KOKORO = MODELS / "kokoro-onnx"
VOICE = os.environ.get("KORTEX_VOICE", "af_heart")
SPEED = 1.0
PLAY = ("pw-play", "--raw", "--rate", "24000", "--channels", "1", "--format", "f32", "-")

Synthesize = Callable[[str], numpy.ndarray]  # text to 24 kHz float32 samples

log = logging.getLogger(__name__)

SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n+")
CODE_BLOCK = re.compile(r"```.*?(```|$)", re.S)
LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
URL = re.compile(r"https?://\S+")
MARKUP = re.compile(r"[`*_#>|~]+")
BULLET = re.compile(r"^\s*(?:[-+]|\d+\.)\s+", re.M)


def load_kokoro() -> Synthesize:
    os.environ.setdefault("ONNX_PROVIDER", "CPUExecutionProvider")
    from kokoro_onnx import Kokoro

    kokoro = Kokoro(str(KOKORO / "kokoro-v1.0.int8.onnx"), str(KOKORO / "voices-v1.0.bin"))

    def synthesize(text: str) -> numpy.ndarray:
        samples, _rate = kokoro.create(text, voice=VOICE, speed=SPEED, lang="en-us")
        return samples

    return synthesize


def speakable(text: str) -> str:
    """Text as it should be said: no code, link targets, URLs or Markdown symbols."""
    text = CODE_BLOCK.sub(" ", text)
    text = LINK.sub(r"\1", text)
    text = URL.sub(" ", text)
    text = BULLET.sub("", text)
    text = MARKUP.sub("", text)
    return " ".join(text.split())


class Sentences:
    """Collects streamed text and hands back each sentence once it's complete."""

    def __init__(self) -> None:
        self._pending = ""

    def add(self, text: str) -> list[str]:
        self._pending += text
        parts = SENTENCE_END.split(self._pending)
        self._pending = parts.pop()  # the unfinished end
        return [part for part in parts if part.strip()]

    def rest(self) -> list[str]:
        rest, self._pending = self._pending, ""
        return [rest] if rest.strip() else []


class Speaker:
    """Speaks one reply at a time; start() or stop() cut off whatever is playing."""

    def __init__(self, synthesizer: Lazy[Synthesize] | None = None, play: Sequence[str] = PLAY) -> None:
        self.synthesizer = synthesizer or Lazy(load_kokoro)
        self._play = play
        self._queue: asyncio.Queue[str | None] | None = None
        self._task: asyncio.Task | None = None

    @property
    def speaking(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        await self.stop()
        self._queue = asyncio.Queue()
        self._task = asyncio.create_task(self._speak(self._queue))

    def say(self, text: str) -> None:
        if self._queue is not None:
            self._queue.put_nowait(text)

    def finish(self) -> None:
        """Nothing more to say: play what's queued, then end."""
        if self._queue is not None:
            self._queue.put_nowait(None)
            self._queue = None

    async def stop(self) -> None:
        task, self._task, self._queue = self._task, None, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def wait(self) -> None:
        """Until the current reply has been spoken (for tests and scripts)."""
        if self._task is not None:
            await self._task

    async def _speak(self, queue: asyncio.Queue[str | None]) -> None:
        player: asyncio.subprocess.Process | None = None
        started = time.monotonic()
        try:
            synthesize = await self.synthesizer.get()
            while (text := await queue.get()) is not None:
                if not (said := speakable(text)):
                    continue
                samples = await asyncio.to_thread(synthesize, said)
                if player is None:
                    log.info("first speech %.2f s after the reply started", time.monotonic() - started)
                    player = await asyncio.create_subprocess_exec(
                        *self._play, stdin=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
                    )
                player.stdin.write(samples.astype(numpy.float32).tobytes())
                await player.stdin.drain()
            if player is not None:
                player.stdin.close()
                await player.wait()  # let the last sentence finish playing
        finally:
            if player is not None and player.returncode is None:
                player.kill()
                await player.wait()
