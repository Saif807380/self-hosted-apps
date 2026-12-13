"""The Kortex chat window. Meta+A (rebindable in System Settings → Shortcuts → Kortex)
shows and hides it.

Runs on the system Python and its PySide6 package, not the uv venv: pip's
PySide6 bundles its own Qt, which can't load KDE's QML modules (layer-shell,
the Breeze style).

    /usr/bin/python3 kortex/ui/main.py
"""

import signal
import sys
from pathlib import Path

from PySide6.QtCore import QMetaObject, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine

from chat import ChatController
from shortcut import META, GlobalShortcut

QML = Path(__file__).resolve().parent / "qml" / "ChatWindow.qml"
KEY_A = 0x41


def main() -> int:
    app = QGuiApplication(sys.argv)
    app.setApplicationName("Kortex")
    app.setQuitOnLastWindowClosed(False)  # hiding the window must not quit

    chat = ChatController()
    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty("chat", chat)
    engine.load(QML)
    if not engine.rootObjects():
        return 1
    window = engine.rootObjects()[0]

    shortcut = GlobalShortcut("kortex", "toggle-chat", "Kortex", "Open or close the chat", META | KEY_A)
    shortcut.pressed.connect(lambda: QMetaObject.invokeMethod(window, "toggle"))

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: app.quit())
    tick = QTimer(interval=250)  # lets Python run its signal handlers while Qt's loop runs
    tick.timeout.connect(lambda: None)
    tick.start()

    return app.exec()  # Qt's event loop, not a process exec


if __name__ == "__main__":
    sys.exit(main())
