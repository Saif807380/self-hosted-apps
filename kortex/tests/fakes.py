"""A stand-in for tools.kde_os.run: records commands, answers with canned output."""

from collections.abc import Sequence
from pathlib import Path

from tools.kde_os import CommandFailed

# Real output captured from this desktop, 2026-12-13.
DESKTOP_OUTPUT = {
    "wpctl get-volume": "Volume: 0.75\n",
    "pactl -f json list sinks": (
        '[{"index": 59, "name": "hdmi1", "description": "HDMI / DisplayPort 1 Output"},'
        ' {"index": 60, "name": "speaker", "description": "Speaker"}]'
    ),
    "pactl get-default-sink": "speaker\n",
    "qdbus6 org.kde.ScreenBrightness /org/kde/ScreenBrightness org.kde.ScreenBrightness.DisplaysDBusNames": "display3\n",
    "qdbus6 org.kde.ScreenBrightness /org/kde/ScreenBrightness/display3 org.kde.ScreenBrightness.Display.Label": "LG Electronics LG ULTRAGEAR\n",
    "qdbus6 org.kde.ScreenBrightness /org/kde/ScreenBrightness/display3 org.kde.ScreenBrightness.Display.Brightness": "6000\n",
    "qdbus6 org.kde.ScreenBrightness /org/kde/ScreenBrightness/display3 org.kde.ScreenBrightness.Display.MaxBrightness": "10000\n",
    "qdbus6 org.kde.KWin /org/kde/KWin/NightLight org.kde.KWin.NightLight.enabled": "true\n",
    "qdbus6 org.kde.KWin /org/kde/KWin/NightLight org.kde.KWin.NightLight.inhibited": "false\n",
    "kreadconfig6": "BreezeDark\n",
    "nmcli -t -f WIFI radio": "enabled\n",
    "nmcli -t -f NAME,TYPE connection show --active": "Airtel_B301:802-11-wireless\ntailscale0:tun\nlo:loopback\n",
    "bluetoothctl show": "Controller 00:11 cachyos\n\tPowered: yes\n",
    "bluetoothctl devices Paired": "Device DC:2C:26:D0:06:B8 Keychron K2\nDevice 2C:FD:B4:69:61:D6 JBL FLIP 6\n",
    "bluetoothctl devices Connected": "Device DC:2C:26:D0:06:B8 Keychron K2\n",
    "playerctl status": "Paused\n",
    "playerctl metadata": "Artist - Song\n",
}


class FakeRun:
    def __init__(self, outputs: dict[str, str] | None = None, fail: Sequence[str] = ()) -> None:
        self.outputs = DESKTOP_OUTPUT | (outputs or {})
        self.fail = fail
        self.calls: list[str] = []

    async def __call__(self, args: Sequence[str]) -> str:
        command = " ".join(args)
        self.calls.append(command)
        if any(command.startswith(prefix) for prefix in self.fail):
            raise CommandFailed(f"{command}: failed")
        # Longest matching prefix, so a specific entry beats a general one.
        matches = [prefix for prefix in self.outputs if command.startswith(prefix)]
        return self.outputs[max(matches, key=len)] if matches else ""

    def changes(self) -> list[str]:
        """The commands that change something (everything but the state reads above)."""
        return [c for c in self.calls if not any(c.startswith(p) for p in DESKTOP_OUTPUT)]


def write_app(directory: Path, app_id: str, name: str, **fields: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    lines = ["[Desktop Entry]", "Type=Application", f"Name={name}", f"Exec={app_id}"]
    lines += [f"{key}={value}" for key, value in fields.items()]
    (directory / f"{app_id}.desktop").write_text("\n".join(lines) + "\n")
