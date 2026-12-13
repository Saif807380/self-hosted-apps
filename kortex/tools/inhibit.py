"""Blocking sleep and screen locking, as the system tray's "Block sleep and screen
locking" toggle does.

It uses the two freedesktop inhibit calls KDE implements: ScreenSaver.Inhibit
stops idle dimming and locking, and PowerManagement.Inhibit stops automatic
sleep. KDE drops an inhibition when the D-Bus connection that asked for it
closes, so this keeps one session-bus connection open for as long as the block
lasts. That also means a daemon restart releases the block, which is the safe
direction to fail in. Manual lock and suspend still work while blocked.
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from dbus_fast import Message, MessageType
from dbus_fast.aio import MessageBus

APP_NAME = "Kortex"
INHIBITORS = (
    ("org.freedesktop.ScreenSaver", "/ScreenSaver", "org.freedesktop.ScreenSaver"),
    ("org.freedesktop.PowerManagement", "/org/freedesktop/PowerManagement/Inhibit",
     "org.freedesktop.PowerManagement.Inhibit"),
)


class InhibitFailed(Exception):
    pass


async def session_bus() -> MessageBus:
    return await MessageBus().connect()


class SleepBlocker:
    def __init__(self, connect: Callable[[], Awaitable] = session_bus, seconds_per_minute: float = 60) -> None:
        self._connect = connect
        self._seconds_per_minute = seconds_per_minute  # shortened in tests
        self._bus = None
        self._cookies: list[tuple[tuple[str, str, str], int]] = []
        self._expiry: asyncio.TimerHandle | None = None
        self.until: datetime | None = None
        self.reason = ""

    @property
    def active(self) -> bool:
        return self._bus is not None

    async def block(self, reason: str, minutes: int | None) -> None:
        """Block sleep and screen locking, for `minutes` or until released. Blocking again while
        blocked only changes how long it lasts."""
        if not self.active:
            bus = await self._connect()
            try:
                for target in INHIBITORS:
                    cookie = await _call(bus, target, "Inhibit", "ss", [APP_NAME, reason])
                    self._cookies.append((target, cookie))
            except Exception:
                bus.disconnect()
                self._cookies.clear()
                raise
            self._bus = bus
            self.reason = reason
        self._cancel_expiry()
        self.until = None
        if minutes is not None:
            self.until = datetime.now() + timedelta(minutes=minutes)
            self._expiry = asyncio.get_running_loop().call_later(
                minutes * self._seconds_per_minute, lambda: asyncio.ensure_future(self.release())
            )

    async def release(self) -> None:
        self._cancel_expiry()
        if not self.active:
            return
        bus, cookies = self._bus, self._cookies
        self._bus, self._cookies, self.until, self.reason = None, [], None, ""
        try:
            for target, cookie in cookies:
                await _call(bus, target, "UnInhibit", "u", [cookie])
        finally:
            bus.disconnect()  # closing the connection releases anything left, too

    def _cancel_expiry(self) -> None:
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None


async def _call(bus, target: tuple[str, str, str], member: str, signature: str, body: list):
    destination, path, interface = target
    reply = await bus.call(Message(
        destination=destination, path=path, interface=interface, member=member, signature=signature, body=body,
    ))
    if reply.message_type == MessageType.ERROR:
        raise InhibitFailed(f"{interface}.{member}: {reply.error_name} {reply.body}")
    return reply.body[0] if reply.body else None
