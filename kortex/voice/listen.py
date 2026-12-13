"""Push-to-talk listening (PRD FR-5.1, FR-5.2): record the default microphone while the
shortcut is held, then transcribe it with Parakeet TDT 0.6B v2 (sherpa-onnx, int8).

Audio is kept in memory and never written to disk; only the transcript goes on, as an
ordinary chat message. Recording uses `pw-record` with a fixed argument list (no shell).
Parakeet returns nothing for silence or faint noise, so no separate voice-activity
detector is needed to notice that nothing was said.
"""

import asyncio
import logging
import signal
import time
from collections.abc import Callable, Sequence

import numpy

from . import MODELS, Lazy

PARAKEET = MODELS / "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8"
RATE = 16000
RECORD = ("pw-record", "--raw", "--rate", str(RATE), "--channels", "1", "--format", "s16", "-")
MAX_SECONDS = 60
THREADS = 4

Transcribe = Callable[[numpy.ndarray], str]

log = logging.getLogger(__name__)


def load_parakeet() -> Transcribe:
    import sherpa_onnx

    recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=str(PARAKEET / "encoder.int8.onnx"), decoder=str(PARAKEET / "decoder.int8.onnx"),
        joiner=str(PARAKEET / "joiner.int8.onnx"), tokens=str(PARAKEET / "tokens.txt"),
        model_type="nemo_transducer", num_threads=THREADS,
    )

    def transcribe(audio: numpy.ndarray) -> str:
        stream = recognizer.create_stream()
        stream.accept_waveform(RATE, audio)
        recognizer.decode_stream(stream)
        return stream.result.text

    return transcribe


class Listener:
    def __init__(self, transcriber: Lazy[Transcribe] | None = None, record: Sequence[str] = RECORD) -> None:
        self.transcriber = transcriber or Lazy(load_parakeet)
        self._record = record
        self._process: asyncio.subprocess.Process | None = None
        self._reading: asyncio.Task[bytes] | None = None
        self._warming: asyncio.Task | None = None

    @property
    def listening(self) -> bool:
        return self._process is not None

    async def start(self) -> None:
        if self.listening:
            return
        self._process = await asyncio.create_subprocess_exec(
            *self._record, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        self._reading = asyncio.create_task(read_capped(self._process.stdout, MAX_SECONDS * RATE * 2))
        # Load Parakeet (about 3 s the first time) while the user is still talking.
        self._warming = asyncio.create_task(self.transcriber.get())

    async def stop(self) -> str:
        """What was said since start(), or "" if nothing was (or nothing was recording)."""
        if self._process is None or self._reading is None:
            return ""
        process, reading = self._process, self._reading
        self._process = self._reading = None
        if process.returncode is None:
            process.send_signal(signal.SIGINT)
        raw = await reading
        await process.wait()
        audio = numpy.frombuffer(raw[: len(raw) // 2 * 2], dtype="<i2").astype(numpy.float32) / 32768
        if len(audio) < RATE // 4:  # under a quarter of a second: a tap, not speech
            return ""
        started = time.monotonic()
        transcribe = await self.transcriber.get()
        text = (await asyncio.to_thread(transcribe, audio)).strip()
        log.info("transcribed %.1f s of speech in %.2f s", len(audio) / RATE, time.monotonic() - started)
        return text


async def read_capped(stream: asyncio.StreamReader, limit: int) -> bytes:
    """Everything up to `limit` bytes; the rest is read and dropped so the recorder never blocks."""
    kept = bytearray()
    while chunk := await stream.read(65536):
        kept += chunk[: max(limit - len(kept), 0)]
    return bytes(kept)
