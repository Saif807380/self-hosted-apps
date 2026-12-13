"""Circle-to-search's capture (PRD FR-2): Spectacle's own region picker, saved
straight to a file in background mode, with no notification.

Screenshots go to a folder only this user can read, under the runtime
directory (/run/user/<uid>, a tmpfs cleared at logout). Each new capture
deletes the previous ones; the daemon has already read and stored those.
"""

import os
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, Signal

CAPTURES = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "kortex"
SPECTACLE = ["spectacle", "--region", "--background", "--nonotify", "--output"]


class RegionCapture(QObject):
    captured = Signal(str)  # the screenshot's path; not emitted if the user cancels

    def __init__(self) -> None:
        super().__init__()
        self._process = QProcess(self)
        self._process.finished.connect(self._on_finished)
        self._path: Path | None = None

    def start(self) -> None:
        if self._process.state() != QProcess.ProcessState.NotRunning:
            return  # a capture is already on screen
        CAPTURES.mkdir(mode=0o700, exist_ok=True)
        for old in CAPTURES.glob("capture-*.png"):
            old.unlink(missing_ok=True)
        self._path = CAPTURES / f"capture-{os.urandom(4).hex()}.png"
        self._process.start(SPECTACLE[0], [*SPECTACLE[1:], str(self._path)])

    def _on_finished(self) -> None:
        # Cancelling the picker (Escape) leaves no file, whatever the exit code.
        if self._path is not None and self._path.is_file() and self._path.stat().st_size > 0:
            self.captured.emit(str(self._path))
