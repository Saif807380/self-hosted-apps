"""Blocking sleep and screen locking, as the system tray's "Block sleep and screen
locking" toggle does.

It uses the two freedesktop inhibit calls KDE implements: ScreenSaver.Inhibit
stops idle dimming and locking, and PowerManagement.Inhibit stops automatic
sleep. KDE drops an inhibition when the D-Bus connection that asked for it
closes, so this keeps one session-bus connection open for as long as the block
lasts. Manual lock and suspend still work while blocked.

A daemon restart (an update, or systemd restarting it after a crash) closes that
connection, so an active block is also written to STATE_FILE and restore() puts it
back when the daemon starts, with its original end time. STATE_FILE is under the
runtime directory, which is cleared at logout: a block never outlives the session.
"""

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path

from dbus_fast import Message, MessageType
from dbus_fast.aio import MessageBus

log = logging.getLogger(__name__)

APP_NAME = "Kortex"
STATE_FILE = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "kortex" / "sleep-block.json"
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
    def __init__(
        self,
        connect: Callable[[], Awaitable] = session_bus,
        seconds_per_minute: float = 60,
        state_file: Path | None = None,  # the daemon passes STATE_FILE; tests a temporary one
    ) -> None:
        self._connect = connect
        self._seconds_per_minute = seconds_per_minute  # shortened in tests
        self._state_file = state_file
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
        await self._block_until(reason, None if minutes is None else datetime.now() + timedelta(minutes=minutes))
        self._save()

    async def restore(self) -> None:
        """Put back a block the previous daemon process had, if it hasn't ended."""
        if self._state_file is None or not self._state_file.exists():
            return
        try:
            state = json.loads(self._state_file.read_text())
            until = datetime.fromisoformat(state["until"]) if state["until"] else None
        except (OSError, ValueError, KeyError):
            log.warning("ignoring an unreadable %s", self._state_file)
            self._state_file.unlink(missing_ok=True)
            return
        if until is not None and until <= datetime.now():
            self._state_file.unlink(missing_ok=True)
            return
        await self._block_until(state.get("reason") or "Asked in Kortex", until)
        log.info("restored the sleep block%s", f" until {until:%H:%M}" if until else "")

    async def _block_until(self, reason: str, until: datetime | None) -> None:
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
        self.until = until
        if until is not None:
            minutes = (until - datetime.now()).total_seconds() / 60
            self._expiry = asyncio.get_running_loop().call_later(
                max(minutes, 0) * self._seconds_per_minute, lambda: asyncio.ensure_future(self.release())
            )

    async def release(self) -> None:
        self._cancel_expiry()
        if self._state_file is not None:
            self._state_file.unlink(missing_ok=True)
        if not self.active:
            return
        bus, cookies = self._bus, self._cookies
        self._bus, self._cookies, self.until, self.reason = None, [], None, ""
        try:
            for target, cookie in cookies:
                await _call(bus, target, "UnInhibit", "u", [cookie])
        finally:
            bus.disconnect()  # closing the connection releases anything left, too

    def _save(self) -> None:
        if self._state_file is None:
            return
        self._state_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        until = self.until.isoformat() if self.until else None
        self._state_file.write_text(json.dumps({"reason": self.reason, "until": until}))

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
