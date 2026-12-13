"""Typed controls for this KDE Plasma 6 desktop.

Each control runs a fixed command with validated arguments, as an argument list
with no shell (asyncio's subprocess *exec*, never *shell*), so nothing the model
writes is ever interpreted by a shell. Commands go through `run`, so tests
substitute a fake.

Lock and suspend go through KDE's D-Bus services rather than loginctl or
systemctl: once the daemon is a systemd user service it has no login session,
which those two need, while ScreenSaver and PowerDevil act for the session.
"""

import asyncio
import configparser
import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field
from pydantic_ai import ModelRetry

from .inhibit import InhibitFailed, SleepBlocker

Run = Callable[[Sequence[str]], Awaitable[str]]

log = logging.getLogger(__name__)

SINK = "@DEFAULT_AUDIO_SINK@"
BRIGHTNESS = ("org.kde.ScreenBrightness", "/org/kde/ScreenBrightness")
DISPLAY_IFACE = "org.kde.ScreenBrightness.Display"
NIGHT_LIGHT = ("org.kde.KWin", "/org/kde/KWin/NightLight", "org.kde.KWin.NightLight")
KWIN_SHORTCUTS = ("org.kde.kglobalaccel", "/component/kwin", "org.kde.kglobalaccel.Component.invokeShortcut")
COLOR_SCHEMES = {"dark": "BreezeDark", "light": "BreezeLight"}
APP_DIRS = (
    Path("/usr/share/applications"),
    Path("/var/lib/flatpak/exports/share/applications"),
    Path.home() / ".local/share/applications",  # last: user entries override system ones
)
MAC_ADDRESS = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
APP_RESULTS = 5

Percent = Annotated[int, Field(ge=0, le=100, description="0 to 100")]
MediaAction = Literal["play", "pause", "play-pause", "next", "previous", "stop"]


class CommandFailed(Exception):
    pass


async def run(args: Sequence[str], timeout: float = 15) -> str:
    """Run a command (argument list, no shell); its stdout, or CommandFailed."""
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        raise CommandFailed(f"{args[0]} timed out") from None
    if proc.returncode != 0:
        raise CommandFailed(f"{' '.join(args[:3])}: {err.decode().strip() or f'exit {proc.returncode}'}")
    return out.decode()


@dataclass(frozen=True)
class App:
    id: str
    name: str
    tags: str  # generic name and keywords, lower-cased
    comment: str


@dataclass(frozen=True)
class Display:
    path: str
    label: str
    value: int
    max: int


class Desktop:
    def __init__(self, run: Run = run, app_dirs: Sequence[Path] = APP_DIRS, blocker: SleepBlocker | None = None) -> None:
        self._run = run
        self._app_dirs = app_dirs
        self._blocker = blocker or SleepBlocker()

    # ------------------------------------------------------------ read-only

    async def status(self) -> dict:
        """Volume, mute, audio output, brightness, Night Color, colour scheme, Wi-Fi, Bluetooth,
        media, and whether Kortex is blocking sleep, in one call. Use it for any question about the
        desktop's current state."""
        parts = {
            "sleep_blocked": self._sleep_blocked(),
            "audio": self._audio(),
            "brightness": self._brightness(),
            "night_color_on": self._night_color_on(),
            "color_scheme": self._color_scheme(),
            "wifi": self._wifi(),
            "bluetooth": self._bluetooth(),
            "media": self._media(),
        }
        results = await asyncio.gather(*parts.values(), return_exceptions=True)
        return {
            key: "unavailable" if isinstance(value, Exception) else value
            for key, value in zip(parts, results)
        }

    async def list_audio_outputs(self) -> list[dict]:
        """The audio output devices, with the index set_audio_output takes."""
        sinks = json.loads(await self._run(["pactl", "-f", "json", "list", "sinks"]))
        default = (await self._run(["pactl", "get-default-sink"])).strip()
        return [
            {"index": s["index"], "name": s["description"], "default": s["name"] == default} for s in sinks
        ]

    async def find_apps(self, query: str) -> list[dict]:
        """Installed apps matching a name or purpose (e.g. "firefox", "text editor"), best first,
        with the app_id launch_app takes."""
        return [{"app_id": app.id, "name": app.name} for app in search_apps(self.apps(), query)]

    async def list_bluetooth_devices(self) -> list[dict]:
        """Paired Bluetooth devices, their addresses, and whether each is connected."""
        paired = parse_bluetooth_devices(await self._run(["bluetoothctl", "devices", "Paired"]))
        connected = parse_bluetooth_devices(await self._run(["bluetoothctl", "devices", "Connected"]))
        return [{"address": a, "name": n, "connected": a in connected} for a, n in paired.items()]

    # -------------------------------------------- safe changes (each says what it did)

    async def set_volume(self, percent: Percent) -> str:
        """Set the output volume."""
        await self._run(["wpctl", "set-volume", SINK, f"{percent}%"])
        return f"Volume set to {percent}%"

    async def change_volume(self, delta: Annotated[int, Field(ge=-100, le=100)]) -> str:
        """Raise (positive) or lower (negative) the output volume by this many percentage points."""
        step = f"{abs(delta)}%{'+' if delta >= 0 else '-'}"
        await self._run(["wpctl", "set-volume", "-l", "1.0", SINK, step])
        percent, _ = parse_volume(await self._run(["wpctl", "get-volume", SINK]))
        return f"Volume {'up' if delta >= 0 else 'down'} to {percent}%"

    async def set_muted(self, muted: bool) -> str:
        """Mute or unmute the output."""
        await self._run(["wpctl", "set-mute", SINK, "1" if muted else "0"])
        return "Muted" if muted else "Unmuted"

    async def set_audio_output(self, index: int) -> str:
        """Switch audio to the output with this index (from list_audio_outputs)."""
        outputs = {o["index"]: o["name"] for o in await self.list_audio_outputs()}
        if index not in outputs:
            raise ModelRetry(f"No output {index}. Outputs: {outputs}")
        await self._run(["wpctl", "set-default", str(index)])
        return f"Audio output: {outputs[index]}"

    async def set_brightness(self, percent: Percent, display: str | None = None) -> str:
        """Set screen brightness, on every display or on one named display."""
        displays = await self._displays()
        chosen = [d for d in displays if display is None or display.lower() in d.label.lower()]
        if not chosen:
            raise ModelRetry(f"No display matching {display!r}. Displays: {[d.label for d in displays]}")
        for d in chosen:
            value = round(percent * d.max / 100)
            await self._run(["qdbus6", BRIGHTNESS[0], d.path, f"{DISPLAY_IFACE}.SetBrightness", str(value), "0"])
        return f"Brightness set to {percent}%"

    async def set_night_color(self, on: bool) -> str:
        """Turn Night Color (the warm evening tint) on or off."""
        if not await self._night_property("enabled"):
            raise ModelRetry("Night Color is disabled in System Settings, so it can't be toggled from here.")
        if await self._night_color_on() == on:
            return f"Night Color is already {'on' if on else 'off'}"
        await self._run(["qdbus6", *KWIN_SHORTCUTS, "Toggle Night Color"])
        return f"Night Color {'on' if on else 'off'}"

    async def set_color_scheme(self, scheme: Literal["dark", "light"]) -> str:
        """Switch the desktop to the dark or light Breeze colour scheme."""
        await self._run(["plasma-apply-colorscheme", COLOR_SCHEMES[scheme]])
        return f"{scheme.capitalize()} mode on"

    async def launch_app(self, app_id: str) -> str:
        """Open an app by the app_id find_apps returned."""
        app = {app.id: app for app in self.apps()}.get(app_id.removesuffix(".desktop"))
        if app is None:
            raise ModelRetry(f"Unknown app_id {app_id!r}. Call find_apps first.")
        # KDE's launcher starts the app in its own systemd unit, so it outlives the daemon.
        await self._run(["kstart", "--application", app.id])
        return f"Opened {app.name}"

    async def set_wifi(self, on: bool) -> str:
        """Turn Wi-Fi on or off."""
        await self._run(["nmcli", "radio", "wifi", "on" if on else "off"])
        return f"Wi-Fi {'on' if on else 'off'}"

    async def set_bluetooth(self, on: bool) -> str:
        """Turn Bluetooth on or off."""
        await self._run(["bluetoothctl", "power", "on" if on else "off"])
        return f"Bluetooth {'on' if on else 'off'}"

    async def connect_bluetooth_device(self, address: str, connect: bool = True) -> str:
        """Connect to (or disconnect from) a paired Bluetooth device, by the address list_bluetooth_devices gives."""
        if not MAC_ADDRESS.match(address):
            raise ModelRetry(f"{address!r} isn't a Bluetooth address. Call list_bluetooth_devices.")
        devices = {d["address"]: d["name"] for d in await self.list_bluetooth_devices()}
        if address not in devices:
            raise ModelRetry(f"{address} isn't a paired device. Paired: {devices}")
        await self._run(["bluetoothctl", "connect" if connect else "disconnect", address])
        return f"{'Connected to' if connect else 'Disconnected from'} {devices[address]}"

    async def control_media(self, action: MediaAction) -> str:
        """Play, pause, skip or stop whatever media is playing."""
        await self._run(["playerctl", action])
        labels = {"play-pause": "Play/pause", "next": "Next track", "previous": "Previous track"}
        return labels.get(action, action.capitalize())

    async def block_sleep(
        self,
        minutes: Annotated[int | None, Field(ge=1, le=1440, description="omit to block until allowed again")] = None,
        reason: str = "Asked in Kortex",
    ) -> str:
        """Keep the computer awake: block automatic sleep and screen locking ("caffeine"), for some
        minutes or until allow_sleep. Locking or suspending on request still works."""
        try:
            await self._blocker.block(reason, minutes)
        except InhibitFailed as exc:
            raise CommandFailed(str(exc)) from exc
        until = self._blocker.until
        return f"Sleep and screen locking blocked until {until:%H:%M}" if until else "Sleep and screen locking blocked"

    async def restore_sleep_block(self) -> None:
        """At daemon startup: put back a sleep block the previous process had (inhibit.py)."""
        try:
            await self._blocker.restore()
        except InhibitFailed:
            log.warning("couldn't restore the sleep block", exc_info=True)

    async def allow_sleep(self) -> str:
        """Undo block_sleep: let the computer sleep and lock on idle again."""
        if not self._blocker.active:
            return "Sleep and screen locking weren't blocked"
        await self._blocker.release()
        return "Sleep and screen locking allowed again"

    async def lock_screen(self) -> str:
        """Lock the screen."""
        await self._run(["qdbus6", "org.freedesktop.ScreenSaver", "/ScreenSaver", "org.freedesktop.ScreenSaver.Lock"])
        return "Screen locked"

    # ------------------------------------------------ privileged (needs approval)

    async def suspend(self) -> str:
        """Suspend the computer to RAM (sleep)."""
        await self._run([
            "qdbus6", "org.kde.Solid.PowerManagement",
            "/org/kde/Solid/PowerManagement/Actions/SuspendSession",
            "org.kde.Solid.PowerManagement.Actions.SuspendSession.suspendToRam",
        ])
        return "Suspending"

    # ------------------------------------------------------------------ state

    async def _sleep_blocked(self) -> dict | bool:
        if not self._blocker.active:
            return False
        return {"until": self._blocker.until.strftime("%H:%M") if self._blocker.until else None}

    async def _audio(self) -> dict:
        percent, muted = parse_volume(await self._run(["wpctl", "get-volume", SINK]))
        output = next((o["name"] for o in await self.list_audio_outputs() if o["default"]), None)
        return {"volume_percent": percent, "muted": muted, "output": output}

    async def _displays(self) -> list[Display]:
        names = (await self._run(["qdbus6", *BRIGHTNESS, "org.kde.ScreenBrightness.DisplaysDBusNames"])).split()
        displays = []
        for name in names:
            path = f"{BRIGHTNESS[1]}/{name}"
            label, value, maximum = await asyncio.gather(*(
                self._run(["qdbus6", BRIGHTNESS[0], path, f"{DISPLAY_IFACE}.{prop}"])
                for prop in ("Label", "Brightness", "MaxBrightness")
            ))
            displays.append(Display(path, label.strip(), int(value), int(maximum)))
        return displays

    async def _brightness(self) -> dict:
        return {d.label: round(d.value * 100 / d.max) for d in await self._displays()}

    async def _night_property(self, name: str) -> bool:
        return (await self._run(["qdbus6", *NIGHT_LIGHT[:2], f"{NIGHT_LIGHT[2]}.{name}"])).strip() == "true"

    async def _night_color_on(self) -> bool:
        # The toggle shortcut inhibits Night Color rather than disabling it.
        return await self._night_property("enabled") and not await self._night_property("inhibited")

    async def _color_scheme(self) -> str:
        args = ["kreadconfig6", "--file", "kdeglobals", "--group", "General", "--key", "ColorScheme"]
        return (await self._run(args)).strip()

    async def _wifi(self) -> dict:
        radio = (await self._run(["nmcli", "-t", "-f", "WIFI", "radio"])).strip() == "enabled"
        active = parse_nmcli(await self._run(["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show", "--active"]))
        network = next((name for name, kind in active if kind == "802-11-wireless"), None)
        return {"on": radio, "network": network}

    async def _bluetooth(self) -> dict:
        powered = "Powered: yes" in await self._run(["bluetoothctl", "show"])
        connected = parse_bluetooth_devices(await self._run(["bluetoothctl", "devices", "Connected"]))
        return {"on": powered, "connected": list(connected.values())}

    async def _media(self) -> dict | None:
        try:
            status = (await self._run(["playerctl", "status"])).strip()
            title = (await self._run(["playerctl", "metadata", "--format", "{{artist}} - {{title}}"])).strip()
        except CommandFailed:
            return None  # no player running
        return {"status": status, "title": title.strip(" -") or None}

    def apps(self) -> list[App]:
        """Visible desktop apps, read fresh each time (a few hundred small files)."""
        found: dict[str, App] = {}
        for directory in self._app_dirs:
            for path in sorted(directory.glob("*.desktop")) if directory.is_dir() else ():
                app = read_desktop_entry(path)
                if app is None:
                    found.pop(path.stem, None)  # a hidden user entry hides the system one
                else:
                    found[app.id] = app
        return list(found.values())


# ---------------------------------------------------------------- parsing

def parse_volume(text: str) -> tuple[int, bool]:
    """`wpctl get-volume` output, e.g. "Volume: 0.75 [MUTED]"."""
    match = re.search(r"Volume:\s*([\d.]+)", text)
    if match is None:
        raise CommandFailed(f"unexpected wpctl output: {text!r}")
    return round(float(match.group(1)) * 100), "[MUTED]" in text


def parse_nmcli(text: str) -> list[list[str]]:
    """nmcli terse output: colon-separated fields, with literal colons escaped as \\:."""
    return [
        [field.replace("\\:", ":") for field in re.split(r"(?<!\\):", line)]
        for line in text.splitlines() if line
    ]


def parse_bluetooth_devices(text: str) -> dict[str, str]:
    """`bluetoothctl devices` lines, "Device <address> <name>", as {address: name}."""
    devices = {}
    for line in text.splitlines():
        parts = line.split(" ", 2)
        if len(parts) == 3 and parts[0] == "Device":
            devices[parts[1]] = parts[2]
    return devices


def read_desktop_entry(path: Path) -> App | None:
    """A launchable app from a .desktop file, or None if it's hidden or not an app."""
    parser = configparser.RawConfigParser(strict=False, interpolation=None)
    parser.optionxform = str  # keys are case-sensitive
    try:
        parser.read(path, encoding="utf-8")
        entry = parser["Desktop Entry"]
    except (configparser.Error, KeyError, UnicodeDecodeError):
        return None
    if entry.get("Type") != "Application" or "Name" not in entry:
        return None
    if entry.get("NoDisplay", "").lower() == "true" or entry.get("Hidden", "").lower() == "true":
        return None
    tags = f"{entry.get('GenericName', '')} {entry.get('Keywords', '').replace(';', ' ')}"
    return App(id=path.stem, name=entry["Name"], tags=tags.lower(), comment=entry.get("Comment", "").lower())


def search_apps(apps: Sequence[App], query: str) -> list[App]:
    """Best first: exact name, name prefix, name substring, then words matching the generic name or
    keywords, then the description. Words match at word starts ("code" matches "Code Editor", not
    "Unicode")."""
    q = query.lower().strip()
    words = [re.compile(rf"\b{re.escape(word)}") for word in q.split()]

    def rank(app: App) -> int | None:
        name = app.name.lower()
        if name == q or app.id.lower() == q:
            return 0
        if name.startswith(q):
            return 1
        if q in name or q in app.id.lower():
            return 2
        if all(word.search(app.tags) or word.search(name) for word in words):
            return 3
        if all(word.search(app.comment) or word.search(app.tags) or word.search(name) for word in words):
            return 4
        return None

    ranked = sorted((r, app.name.lower(), app.id, app) for app in apps if (r := rank(app)) is not None)
    return [app for *_, app in ranked[:APP_RESULTS]]
