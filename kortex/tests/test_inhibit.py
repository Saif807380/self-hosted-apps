"""Blocking sleep and screen locking, against a fake D-Bus connection."""

import asyncio
from types import SimpleNamespace

import pytest
from dbus_fast import MessageType

from daemon.fastpath import fast_path
from tests.fakes import FakeRun
from tools.inhibit import SleepBlocker
from tools.kde_os import Desktop

pytestmark = pytest.mark.anyio


class FakeBus:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, list]] = []
        self.connected = True
        self._next_cookie = 41

    async def call(self, message):
        self.calls.append((message.interface.rsplit(".", 1)[-1], message.member, list(message.body)))
        self._next_cookie += 1
        body = [self._next_cookie] if message.member == "Inhibit" else []
        return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=body)

    def disconnect(self) -> None:
        self.connected = False


@pytest.fixture
def bus():
    return FakeBus()


def blocker(bus: FakeBus, **kwargs) -> SleepBlocker:
    async def connect():
        return bus

    return SleepBlocker(connect=connect, **kwargs)


async def test_blocking_inhibits_both_idle_locking_and_sleep(bus):
    sleep = blocker(bus)

    await sleep.block("Watching a film", minutes=None)

    assert bus.calls == [
        ("ScreenSaver", "Inhibit", ["Kortex", "Watching a film"]),
        ("Inhibit", "Inhibit", ["Kortex", "Watching a film"]),  # org.freedesktop.PowerManagement.Inhibit
    ]
    assert sleep.active and bus.connected


async def test_allowing_again_releases_both_and_closes_the_connection(bus):
    sleep = blocker(bus)
    await sleep.block("x", minutes=None)

    await sleep.release()

    assert bus.calls[2:] == [("ScreenSaver", "UnInhibit", [42]), ("Inhibit", "UnInhibit", [43])]
    assert not sleep.active and not bus.connected


async def test_a_timed_block_releases_itself(bus):
    sleep = blocker(bus, seconds_per_minute=0.01)

    await sleep.block("x", minutes=2)
    assert sleep.until is not None
    await asyncio.sleep(0.1)

    assert not sleep.active and not bus.connected


async def test_blocking_again_only_changes_how_long_it_lasts(bus):
    sleep = blocker(bus, seconds_per_minute=0.01)
    await sleep.block("x", minutes=2)

    await sleep.block("x", minutes=None)  # now until allowed again
    await asyncio.sleep(0.1)

    assert sleep.active
    assert [member for _, member, _ in bus.calls] == ["Inhibit", "Inhibit"]


async def test_keep_awake_is_a_fast_path_command_and_shows_in_status(bus, tmp_path):
    desktop = Desktop(run=FakeRun(), app_dirs=[tmp_path], blocker=blocker(bus))

    reply = await fast_path(desktop, "keep the computer awake")

    assert reply.text == "Sleep and screen locking blocked"
    assert (await desktop.status())["sleep_blocked"] == {"until": None}
    assert (await fast_path(desktop, "allow sleep")).text == "Sleep and screen locking allowed again"
    assert (await desktop.status())["sleep_blocked"] is False
