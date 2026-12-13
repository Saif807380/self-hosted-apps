"""A KDE global shortcut, registered with kglobalaccel, the service behind System
Settings → Shortcuts. It appears there under "Kortex", and a binding the user
changes there is kept: the default is set first, then the present binding with
autoloading, which prefers the saved one.

Registration goes through busctl because the call takes a list of key
sequences (D-Bus type a(ai)), which PySide6's QtDBus can't build. The press
and release signals arrive through QtDBus.
"""

import re
import subprocess

from PySide6.QtCore import SLOT, QObject, Signal, Slot
from PySide6.QtDBus import QDBusConnection

KGLOBALACCEL = ("org.kde.kglobalaccel", "/kglobalaccel", "org.kde.KGlobalAccel")
COMPONENT_IFACE = "org.kde.kglobalaccel.Component"
SET_PRESENT, IS_DEFAULT = 2, 8  # KGlobalAccel::SetShortcutFlag
META = 0x10000000  # Qt::MetaModifier; a key is modifiers | Qt::Key
SHIFT = 0x02000000  # Qt::ShiftModifier


class GlobalShortcut(QObject):
    pressed = Signal()
    released = Signal()

    def __init__(self, component: str, action: str, component_name: str, action_name: str, key: int) -> None:
        super().__init__()
        self._action = action
        action_id = [component, action, component_name, action_name]
        _busctl("doRegister", "as", _strings(action_id))
        for flags in (IS_DEFAULT, SET_PRESENT):
            _busctl("setShortcutKeys", "asa(ai)u", [*_strings(action_id), "1", "4", str(key), "0", "0", "0", str(flags)])

        path = "/component/" + re.sub(r"[^A-Za-z0-9_]", "_", component)
        bus = QDBusConnection.sessionBus()
        for name, slot in (("globalShortcutPressed", "_on_pressed"), ("globalShortcutReleased", "_on_released")):
            if not bus.connect(KGLOBALACCEL[0], path, COMPONENT_IFACE, name, self, SLOT(f"{slot}(QString,QString,qlonglong)")):
                raise RuntimeError(f"couldn't listen for {name} on {path}")

    @Slot(str, str, "qlonglong")
    def _on_pressed(self, component: str, action: str, timestamp: int) -> None:
        if action == self._action:
            self.pressed.emit()

    @Slot(str, str, "qlonglong")
    def _on_released(self, component: str, action: str, timestamp: int) -> None:
        if action == self._action:
            self.released.emit()


def _strings(values: list[str]) -> list[str]:
    return [str(len(values)), *values]


def _busctl(method: str, signature: str, args: list[str]) -> None:
    subprocess.run(
        ["busctl", "--user", "call", *KGLOBALACCEL, method, signature, *args],
        check=True, capture_output=True, timeout=5,
    )
