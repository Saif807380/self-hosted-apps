"""Push-to-talk and spoken replies, with stand-ins for the microphone, the models and the speakers."""

import asyncio
import sys
from pathlib import Path

import numpy
import pytest
from fastapi.testclient import TestClient
from pydantic_ai.models.function import FunctionModel

from daemon.app import NEEDS_APPROVAL, create_app
from tests.test_app import TOOLSET, ask, events, new_chat, scripted
from voice import Lazy
from voice.listen import RATE, Listener
from voice.speak import Sentences, Speaker, speakable

pytestmark = pytest.mark.anyio


def test_replies_are_spoken_without_markdown_links_or_code():
    reply = "**Done.** See [the release notes](https://example.com/notes) or https://x.y/z.\n" \
            "- `kwriteconfig6` ran\n1. second\n```bash\nrm -rf /\n```\n# Next"

    assert speakable(reply) == "Done. See the release notes or kwriteconfig6 ran second Next"


def test_streamed_text_comes_out_a_sentence_at_a_time():
    sentences = Sentences()

    assert sentences.add("Volume is at fif") == []
    assert sentences.add("ty percent. Dark mode is") == ["Volume is at fifty percent."]
    assert sentences.add(" on!\nFirefox is open") == ["Dark mode is on!"]
    assert sentences.add(" too") == []
    assert sentences.rest() == ["Firefox is open too"]
    assert sentences.rest() == []


async def test_a_model_loads_once_on_first_use_and_is_dropped_when_idle():
    loads = []
    model = Lazy(lambda: loads.append(1) or "model", idle_seconds=0)

    assert not model.loaded
    assert await model.get() == await model.get() == "model"
    assert loads == [1]
    model.drop_if_idle()
    assert not model.loaded


# Stands in for pw-record: one second of a 440 Hz tone, then waits to be stopped (SIGINT).
FAKE_MIC = [sys.executable, "-c", f"""
import math, signal, struct, sys, time
signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
tone = b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * n / {RATE}))) for n in range({RATE}))
sys.stdout.buffer.write(tone)
sys.stdout.flush()
time.sleep(30)
"""]


def counting_transcriber() -> Lazy:
    return Lazy(lambda: lambda audio: f"heard {len(audio)} samples, peak {numpy.abs(audio).max():.2f}")


async def test_speech_recorded_while_held_is_transcribed_on_release():
    listener = Listener(counting_transcriber(), record=FAKE_MIC)

    await listener.start()
    assert listener.listening
    await asyncio.sleep(0.5)
    text = await listener.stop()

    assert text == "heard 16000 samples, peak 0.24"
    assert not listener.listening
    assert await listener.stop() == ""  # releasing twice is harmless


async def test_a_tap_with_no_speech_gives_nothing():
    quiet = [sys.executable, "-c", "import signal, sys, time; signal.signal(signal.SIGINT, lambda *_: sys.exit(0)); time.sleep(30)"]
    listener = Listener(counting_transcriber(), record=quiet)

    await listener.start()
    assert await listener.stop() == ""


def fake_player(out: Path) -> list[str]:
    """Stands in for pw-play: saves what it's sent."""
    return [sys.executable, "-c", f"import sys; open({str(out)!r}, 'wb').write(sys.stdin.buffer.read())"]


def tone_per_sentence() -> Lazy:
    return Lazy(lambda: lambda text: numpy.full(len(text), 0.5, dtype=numpy.float32))


async def test_sentences_are_spoken_in_order_and_markdown_is_dropped(tmp_path):
    out = tmp_path / "played.raw"
    speaker = Speaker(tone_per_sentence(), play=fake_player(out))

    await speaker.start()
    speaker.say("**Hello** there.")
    speaker.say("```\ncode only\n```")  # nothing to say: skipped
    speaker.say("Bye.")
    speaker.finish()
    await speaker.wait()

    played = numpy.frombuffer(out.read_bytes(), dtype=numpy.float32)
    assert len(played) == len("Hello there.") + len("Bye.")


async def test_stopping_cuts_the_speech_off(tmp_path):
    out = tmp_path / "played.raw"
    slow = Lazy(lambda: lambda text: (__import__("time").sleep(0.3), numpy.zeros(10, dtype=numpy.float32))[1])
    speaker = Speaker(slow, play=fake_player(out))

    await speaker.start()
    for n in range(20):
        speaker.say(f"Sentence {n}.")
    await asyncio.sleep(0.5)
    assert speaker.speaking
    await speaker.stop()

    assert not speaker.speaking


class FakeListener:
    def __init__(self, text: str) -> None:
        self.text, self.calls = text, []

    async def start(self) -> None:
        self.calls.append("start")

    async def stop(self) -> str:
        self.calls.append("stop")
        return self.text


class FakeSpeaker:
    def __init__(self) -> None:
        self.said, self.calls = [], []

    async def start(self) -> None:
        self.calls.append("start")

    def say(self, text: str) -> None:
        self.said.append(text)

    def finish(self) -> None:
        self.calls.append("finish")

    async def stop(self) -> None:
        self.calls.append("stop")


async def two_sentences(messages, info):
    spoken = "read aloud" in (info.instructions or "")
    yield "Volume is at fifty percent. " if spoken else "Typed reply. "
    yield "Dark mode is on."


@pytest.fixture
def voice_client(settings):
    listener, speaker = FakeListener("set the volume to fifty"), FakeSpeaker()
    app = create_app(settings, models=lambda mode: FunctionModel(stream_function=two_sentences),
                     toolsets=[TOOLSET], listener=listener, speaker=speaker)
    with TestClient(app) as client:
        yield client, listener, speaker


def test_push_to_talk_stops_speech_records_and_transcribes(voice_client):
    client, listener, speaker = voice_client

    assert client.post("/voice/listen").status_code == 204
    heard = client.post("/voice/transcribe").json()

    assert heard == {"text": "set the volume to fifty"}
    assert listener.calls == ["start", "stop"]
    assert speaker.calls == ["stop"]  # pressing push-to-talk silences any reply


def test_a_spoken_question_gets_its_reply_spoken_with_voice_instructions(voice_client):
    client, _, speaker = voice_client

    stream = events(ask(client, new_chat(client), "what's the volume", speak=True))

    assert "".join(d["text"] for n, d in stream if n == "token") == "Volume is at fifty percent. Dark mode is on."
    assert speaker.said == ["Volume is at fifty percent.", "Dark mode is on."]
    assert speaker.calls == ["start", "finish"]


def test_a_typed_question_is_not_spoken(voice_client):
    client, _, speaker = voice_client

    events(ask(client, new_chat(client), "what's the volume"))

    assert speaker.said == [] and speaker.calls == []


def test_a_spoken_question_that_needs_approval_says_so(settings):
    speaker = FakeSpeaker()
    app = create_app(settings, models=lambda mode: FunctionModel(stream_function=scripted),
                     toolsets=[TOOLSET], speaker=speaker)
    with TestClient(app) as client:
        events(ask(client, new_chat(client), "delete the old file", speak=True))

    assert speaker.said == [NEEDS_APPROVAL]


def test_without_voice_set_up_push_to_talk_says_so(settings):
    app = create_app(settings, models=lambda mode: FunctionModel(stream_function=two_sentences))
    with TestClient(app) as client:
        assert client.post("/voice/listen").status_code == 404
