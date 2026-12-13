"""The Kortex chat window. Meta+A shows and hides it; Meta+Shift+A captures a screen
region and opens the window with it attached (circle-to-search). Both can be
rebound in System Settings → Shortcuts → Kortex. Holding Meta+S records a spoken
question (push-to-talk); the reply is read aloud. A tray icon shows whether the
daemon is up, the mode and today's spend.

Runs on the system Python and its PySide6 package, not the uv venv: pip's
PySide6 bundles its own Qt, which can't load KDE's QML modules (layer-shell,
the Breeze style).

    /usr/bin/python3 kortex/ui/main.py
"""

import signal
import sys
from pathlib import Path

from PySide6.QtCore import QMetaObject, QTimer
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtWidgets import QApplication

from capture import RegionCapture
from chat import ChatController
from shortcut import META, SHIFT, GlobalShortcut
from tray import Tray

QML = Path(__file__).resolve().parent / "qml" / "ChatWindow.qml"
KEY_A = 0x41
KEY_S = 0x53
# Time for the compositor to take the hidden window off the screen before the capture.
HIDE_BEFORE_CAPTURE_MS = 200


def main() -> int:
    app = QApplication(sys.argv)  # widgets, for the tray menu; QML runs the same
    app.setApplicationName("Kortex")
    app.setQuitOnLastWindowClosed(False)  # hiding the window must not quit

    chat = ChatController()
    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty("chat", chat)
    engine.load(QML)
    if not engine.rootObjects():
        return 1
    window = engine.rootObjects()[0]

    toggle = GlobalShortcut("kortex", "toggle-chat", "Kortex", "Open or close the chat", META | KEY_A)

    def handle_toggle() -> None:
        QMetaObject.invokeMethod(window, "toggle")

    toggle.pressed.connect(handle_toggle)

    capture = RegionCapture()
    search = GlobalShortcut("kortex", "circle-search", "Kortex", "Ask about a screen region", META | SHIFT | KEY_A)

    def handle_search() -> None:
        window.setProperty("visible", False)  # keep the window out of the screenshot
        QTimer.singleShot(HIDE_BEFORE_CAPTURE_MS, capture.start)

    def handle_captured(path: str) -> None:
        chat.attach(path)
        QMetaObject.invokeMethod(window, "showForCapture")

    search.pressed.connect(handle_search)
    capture.captured.connect(handle_captured)
    talk = GlobalShortcut("kortex", "push-to-talk", "Kortex", "Hold to talk", META | KEY_S)

    def handle_talk() -> None:
        QMetaObject.invokeMethod(window, "showForVoice")
        chat.startListening()

    talk.pressed.connect(handle_talk)
    talk.released.connect(chat.stopListening)
    tray = Tray(chat, toggle=handle_toggle, search=handle_search)  # noqa: F841 -- kept alive for the app's life

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: app.quit())
    tick = QTimer(interval=250)  # lets Python run its signal handlers while Qt's loop runs
    tick.timeout.connect(lambda: None)
    tick.start()

    exit_code = app.exec()  # Qt's event loop, not a process exec
    # Tear the QML down before the controller it binds to, or its bindings run once
    # more against a deleted controller and log TypeErrors on every stop.
    del engine
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
