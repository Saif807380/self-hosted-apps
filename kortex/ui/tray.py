"""The Kortex tray icon (PRD M4): at a glance, whether the daemon is up, the chat's
mode and today's spend. Clicking it opens or closes the chat; its menu also starts
circle-to-search, switches mode, and quits the chat window.

On Plasma, Qt shows this as a StatusNotifierItem in the system tray.
"""

from collections.abc import Callable

from PySide6.QtCore import QObject, QTimer
from PySide6.QtGui import QAction, QActionGroup, QIcon
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from chat import MODES, ChatController

ICON = "dialog-messages"
ICON_DOWN = "dialog-warning"
REFRESH_MS = 60_000


class Tray(QObject):
    def __init__(self, chat: ChatController, toggle: Callable[[], None], search: Callable[[], None]) -> None:
        super().__init__()
        self._chat = chat
        self._menu = QMenu()
        self._menu.addAction("Open or close the chat (Meta+A)", toggle)
        self._menu.addAction("Ask about a screen region (Meta+Shift+A)", search)
        self._menu.addSeparator()
        modes = QActionGroup(self._menu)
        self._modes: dict[str, QAction] = {}
        for mode in MODES:
            action = QAction(f"{mode.capitalize()} mode", self._menu, checkable=True)
            action.triggered.connect(lambda _checked, mode=mode: chat.setMode(mode))
            modes.addAction(action)
            self._menu.addAction(action)
            self._modes[mode] = action
        self._menu.addSeparator()
        self._spent = self._menu.addAction("")
        self._spent.setEnabled(False)  # information, not an action
        self._menu.addSeparator()
        self._menu.addAction("Quit the chat window", QApplication.quit)
        self._menu.aboutToShow.connect(chat.checkDaemon)

        self._icon = QSystemTrayIcon()
        self._icon.setContextMenu(self._menu)
        self._icon.activated.connect(
            lambda reason: toggle() if reason == QSystemTrayIcon.ActivationReason.Trigger else None
        )
        chat.changed.connect(self._update)
        self._refresh = QTimer(self, interval=REFRESH_MS)
        self._refresh.timeout.connect(chat.checkDaemon)
        self._refresh.start()
        self._update()
        self._icon.show()
        chat.checkDaemon()

    def _update(self) -> None:
        mode = self._chat.mode
        self._modes[mode].setChecked(True)
        problem = (
            "the daemon isn't running" if not self._chat.daemonUp
            else "the database is unavailable" if not self._chat.databaseUp
            else None
        )
        self._spent.setText(problem.capitalize() if problem else f"Spent today: {self._chat.spentToday}")
        self._icon.setIcon(QIcon.fromTheme(ICON_DOWN if problem else ICON))
        self._icon.setToolTip(
            f"Kortex: {problem}" if problem else f"Kortex: {mode.capitalize()} mode, {self._chat.spentToday} today"
        )
