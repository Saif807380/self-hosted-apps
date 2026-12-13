"""The chat window's state and its connection to the daemon.

QML binds to ChatController. It talks to the daemon with Qt's own HTTP client
and reads each reply's server-sent events as they arrive, so text appears as
it streams.
"""

import json
from decimal import Decimal

from PySide6.QtCore import Property, QAbstractListModel, QByteArray, QModelIndex, QObject, Qt, QUrl, Signal, Slot
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from protocol import approval_item, items_from_chat, query_body, split_events, tool_item

DAEMON = "http://127.0.0.1:8765"
MODES = ("quick", "normal", "deep")
ROLES = ("kind", "text", "has_image", "tool_call_id", "tool_name", "detail", "approvals", "can_always", "status")
NOT_RUNNING = "The Kortex daemon isn't running."
NOTHING_HEARD = "Didn't catch that. Hold Meta+S while you speak, then let go."
STILL_ANSWERING = "Kortex is still answering. Ask again when it's done."


class MessagesModel(QAbstractListModel):
    def __init__(self) -> None:
        super().__init__()
        self._items: list[dict] = []

    def roleNames(self) -> dict[int, QByteArray]:
        return {Qt.ItemDataRole.UserRole + i: QByteArray(name.encode()) for i, name in enumerate(ROLES)}

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._items)

    def data(self, index: QModelIndex, role: int):
        offset = role - Qt.ItemDataRole.UserRole
        if not index.isValid() or not 0 <= offset < len(ROLES):
            return None
        return self._items[index.row()].get(ROLES[offset], "")

    def reset(self, items: list[dict]) -> None:
        self.beginResetModel()
        self._items = items
        self.endResetModel()

    def append(self, item: dict) -> None:
        row = len(self._items)
        self.beginInsertRows(QModelIndex(), row, row)
        self._items.append(item)
        self.endInsertRows()

    def last(self) -> dict | None:
        return self._items[-1] if self._items else None

    def update(self, match, **changes) -> None:
        for row, item in enumerate(self._items):
            if match(item):
                item.update(changes)
                self.dataChanged.emit(self.index(row), self.index(row))

    def remove(self, match) -> None:
        for row in reversed(range(len(self._items))):
            if match(self._items[row]):
                self.beginRemoveRows(QModelIndex(), row, row)
                del self._items[row]
                self.endRemoveRows()


class ChatController(QObject):
    changed = Signal()
    chatsChanged = Signal()

    def __init__(self, daemon: str = DAEMON) -> None:
        super().__init__()
        self._daemon = daemon
        self._net = QNetworkAccessManager(self)
        self._messages = MessagesModel()
        self._replies: set[QNetworkReply] = set()  # keeps in-flight replies alive
        self._chats: list[dict] = []
        self._chat_id: str | None = None
        self._title = ""
        self._mode = "quick"
        self._cost = Decimal(0)
        self._busy = False
        self._daemon_up = True
        self._attachment = ""  # a screenshot to send with the next message
        self._spent_today = Decimal(0)  # from /health, for the tray
        self._database_up = True
        self._voice = ""  # push-to-talk: "", "listening" or "transcribing"
        self._listen_pending = False  # the /voice/listen request hasn't finished yet
        self._release_waiting = False  # released before it had
        self._buffer = b""
        self._text_open = False  # whether streamed text extends the last assistant item

    # ------------------------------------------------------------ properties

    def _get_messages(self) -> QObject:
        return self._messages

    messages = Property(QObject, _get_messages, constant=True)
    title = Property(str, lambda self: self._title, notify=changed)
    mode = Property(str, lambda self: self._mode, notify=changed)
    cost = Property(str, lambda self: f"${self._cost:.4f}", notify=changed)
    busy = Property(bool, lambda self: self._busy, notify=changed)
    daemonUp = Property(bool, lambda self: self._daemon_up, notify=changed)
    chats = Property("QVariantList", lambda self: self._chats, notify=chatsChanged)
    attachment = Property(str, lambda self: self._attachment, notify=changed)
    spentToday = Property(str, lambda self: f"${self._spent_today:.2f}", notify=changed)
    databaseUp = Property(bool, lambda self: self._database_up, notify=changed)
    voiceState = Property(str, lambda self: self._voice, notify=changed)

    # -------------------------------------------------------- actions (QML)

    @Slot()
    def newChat(self) -> None:
        if self._busy:
            return
        self._chat_id, self._title, self._mode, self._cost = None, "", "quick", Decimal(0)
        self._messages.reset([])
        self.changed.emit()

    @Slot(str)
    def setMode(self, mode: str) -> None:
        if mode in MODES:
            self._mode = mode
            self.changed.emit()

    @Slot(str)
    def attach(self, path: str) -> None:
        self._attachment = path
        self.changed.emit()

    @Slot()
    def clearAttachment(self) -> None:
        self.attach("")

    @Slot(str)
    def send(self, text: str) -> None:
        self._ask(text, speak=False)

    @Slot()
    def startListening(self) -> None:
        """Push-to-talk pressed (or auto-repeating while held)."""
        if self._voice:
            return
        self._voice, self._listen_pending, self._release_waiting = "listening", True, False
        self.changed.emit()
        self._request("POST", "/voice/listen", None, self._on_listening, on_error=self._end_voice)

    @Slot()
    def stopListening(self) -> None:
        """Push-to-talk released. A quick tap can release before the daemon has started
        listening; then the transcription waits for it, so the two can't arrive out of order."""
        if self._voice != "listening":
            return
        if self._listen_pending:
            self._release_waiting = True
            return
        self._transcribe()

    @Slot()
    def quiet(self) -> None:
        """Stop a reply that's being read aloud."""
        self._request("POST", "/voice/quiet", None, lambda _: None, quiet=True)

    def _on_listening(self, _result) -> None:
        self._listen_pending = False
        if self._release_waiting:
            self._transcribe()

    def _transcribe(self) -> None:
        self._voice = "transcribing"
        self.changed.emit()
        self._request("POST", "/voice/transcribe", None, self._on_transcript, on_error=self._end_voice)

    def _on_transcript(self, result: dict) -> None:
        self._end_voice()
        text = (result or {}).get("text", "").strip()
        if not text or self._busy:
            self._messages.append({"kind": "error", "text": STILL_ANSWERING if text else NOTHING_HEARD})
            return
        self._ask(text, speak=True)

    def _end_voice(self) -> None:
        self._voice = ""
        self.changed.emit()

    def _ask(self, text: str, speak: bool) -> None:
        body = query_body(text, self._mode, self._attachment, speak=speak)
        if self._busy or body is None:
            return
        self._messages.append({"kind": "user", "text": body["text"], "has_image": "image_path" in body})
        self._attachment = ""
        self._set_busy(True)
        if self._chat_id is None:
            self._request("POST", "/chats", None, lambda chat: self._start_chat(chat["id"], body))
        else:
            self._stream(f"/chats/{self._chat_id}/query", body)

    @Slot(str)
    def decide(self, decision: str) -> None:
        """Decide every action the chat is waiting on: "once", "always" or "deny"."""
        card = self._messages.last()
        if self._busy or card is None or card["kind"] != "approval" or card["status"] != "pending":
            return
        if decision == "always" and not card["can_always"]:
            return
        self._messages.update(lambda item: item is card, status="denied" if decision == "deny" else "approved")
        self._set_busy(True)
        decisions = {call["tool_call_id"]: decision for call in card["approvals"]}
        self._stream(f"/chats/{self._chat_id}/approve", {"decisions": decisions})

    @Slot()
    def refreshChats(self) -> None:
        self._request("GET", "/chats", None, self._set_chats)

    @Slot(str)
    def openChat(self, chat_id: str) -> None:
        if not self._busy:
            self._request("GET", f"/chats/{chat_id}", None, self._load_chat)

    @Slot()
    def checkDaemon(self) -> None:
        """Updates daemonUp and spentToday; the window shows a banner rather than an error line."""
        self._request("GET", "/health", None, self._set_health, quiet=True)

    def _set_health(self, health: dict) -> None:
        self._database_up = health.get("database") == "up"
        self._spent_today = Decimal(health.get("spent_today_usd") or 0)
        self.changed.emit()

    # ------------------------------------------------------------- daemon

    def _start_chat(self, chat_id: str, body: dict) -> None:
        self._chat_id = chat_id
        self._stream(f"/chats/{chat_id}/query", body)

    def _load_chat(self, chat: dict) -> None:
        self._chat_id = chat["id"]
        self._title = chat["title"] or ""
        self._mode = chat["mode"]
        self._cost = Decimal(chat["cost_usd"])
        self._messages.reset(items_from_chat(chat))
        self.changed.emit()

    def _set_chats(self, chats: list[dict]) -> None:
        self._chats = chats
        self.chatsChanged.emit()

    def _stream(self, path: str, body: dict) -> None:
        self._buffer = b""
        self._text_open = False
        reply = self._send("POST", path, body)
        reply.readyRead.connect(lambda: self._on_stream_data(reply))
        reply.finished.connect(lambda: self._on_stream_finished(reply))

    def _on_stream_data(self, reply: QNetworkReply) -> None:
        if _status(reply) != 200:
            return  # an error body; read whole when finished
        events, self._buffer = split_events(self._buffer + reply.readAll().data())
        for name, data in events:
            self._on_event(name, data)

    def _on_stream_finished(self, reply: QNetworkReply) -> None:
        self._release(reply)
        if _status(reply) != 200:
            self._show_error(reply)
        self._set_busy(False)
        if self._chat_id and not self._title:
            self._request("GET", f"/chats/{self._chat_id}", None, self._take_title)

    def _take_title(self, chat: dict) -> None:
        self._title = chat["title"] or ""
        self.changed.emit()

    def _on_event(self, name: str, data: dict) -> None:
        match name:
            case "token":
                last = self._messages.last()
                if self._text_open and not data["new_part"] and last and last["kind"] == "assistant":
                    self._messages.update(lambda item: item is last, text=last["text"] + data["text"])
                else:
                    self._messages.append({"kind": "assistant", "text": data["text"]})
                self._text_open = True
            case "tool_call":
                self._messages.append(tool_item(data, "running"))
                self._text_open = False
            case "tool_result":
                status = "denied" if data.get("denied") else "done"
                self._messages.update(lambda item: item.get("tool_call_id") == data["tool_call_id"], status=status)
            case "approval_required":
                waiting = {call["tool_call_id"] for call in data["approvals"]}
                self._messages.remove(lambda item: item["kind"] == "tool" and item["tool_call_id"] in waiting)
                self._messages.append(approval_item(data["approvals"]))
                self._text_open = False
            case "done":
                self._cost += Decimal(data["cost_usd"])
                self.changed.emit()
            case "error":
                self._messages.append({"kind": "error", "text": data["message"]})

    # ---------------------------------------------------------------- http

    def _request(self, method: str, path: str, body: dict | None, on_json, quiet: bool = False,
                 on_error=None) -> None:
        reply = self._send(method, path, body)

        def finished() -> None:
            self._release(reply)
            if _status(reply) in (200, 201, 204):
                on_json(json.loads(reply.readAll().data() or b"null"))
                return
            if on_error is not None:
                on_error()
            if not quiet:
                self._show_error(reply)
                self._set_busy(False)

        reply.finished.connect(finished)

    def _send(self, method: str, path: str, body: dict | None) -> QNetworkReply:
        request = QNetworkRequest(QUrl(self._daemon + path))
        request.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, "application/json")
        payload = QByteArray(json.dumps(body).encode()) if body is not None else QByteArray()
        reply = self._net.sendCustomRequest(request, QByteArray(method.encode()), payload)
        self._replies.add(reply)
        return reply

    def _release(self, reply: QNetworkReply) -> None:
        self._replies.discard(reply)
        reply.deleteLater()
        up = reply.error() != QNetworkReply.NetworkError.ConnectionRefusedError
        if up != self._daemon_up:
            self._daemon_up = up
            self.changed.emit()

    def _show_error(self, reply: QNetworkReply) -> None:
        if not self._daemon_up:
            message = NOT_RUNNING
        else:
            try:
                message = json.loads(reply.readAll().data())["detail"]
            except (ValueError, KeyError, TypeError):
                message = reply.errorString()
        self._messages.append({"kind": "error", "text": message})

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.changed.emit()


def _status(reply: QNetworkReply) -> int:
    return reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute) or 0
