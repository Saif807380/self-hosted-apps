// The Kortex chat window: a layer-shell surface docked bottom-right on the
// active screen, expandable to fullscreen. It stays open when another window takes focus
// (so a spoken reply can play while you work); Meta+A or Escape hides it.
// State and daemon traffic live in Python (ui/chat.py), exposed as `chat`.
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import Qt.labs.qmlmodels
import org.kde.layershell 1.0 as LayerShell

ApplicationWindow {
    id: win

    property bool fullscreen: false
    property bool showHistory: false
    readonly property int pad: 12 // transparent border; layer-shell margins are a QMargins QML can't build
    readonly property color negative: "#da4453" // Breeze negative text
    readonly property real textSize: Qt.application.font.pointSize + 2  // a step above the desktop's
    readonly property real smallSize: Qt.application.font.pointSize

    font.pointSize: textSize // inherited by every control in the window

    width: fullscreen ? Screen.width : 420 + 2 * pad
    height: fullscreen ? Screen.height : 600 + 2 * pad
    visible: false
    color: "transparent"
    title: "Kortex"

    LayerShell.Window.scope: "kortex-chat"
    LayerShell.Window.layer: fullscreen ? LayerShell.Window.LayerOverlay : LayerShell.Window.LayerTop
    LayerShell.Window.anchors: fullscreen
        ? (LayerShell.Window.AnchorTop | LayerShell.Window.AnchorBottom | LayerShell.Window.AnchorLeft | LayerShell.Window.AnchorRight)
        : (LayerShell.Window.AnchorBottom | LayerShell.Window.AnchorRight)
    LayerShell.Window.keyboardInteractivity: LayerShell.Window.KeyboardInteractivityOnDemand
    LayerShell.Window.wantsToBeOnActiveScreen: true
    LayerShell.Window.activateOnShow: true

    function toggle() {
        if (visible) {
            hide()
            return
        }
        show()
        requestActivate()
        chat.checkDaemon()
        if (pendingCard)
            pendingCard.takeFocus()
        else
            input.forceActiveFocus()
    }

    // Circle-to-search: a region was just captured and attached; open ready to type.
    function showForCapture() {
        showHistory = false
        show()
        requestActivate()
        chat.checkDaemon()
        messages.follow = true
        input.forceActiveFocus()
    }

    // Push-to-talk: open where the transcript and reply will appear.
    function showForVoice() {
        showHistory = false
        show()
        requestActivate()
        chat.checkDaemon()
        messages.follow = true
    }

    // The approval card waiting for a decision, if any: it gets the keyboard.
    property var pendingCard: null

    SystemPalette { id: pal }

    Shortcut {
        sequence: "Escape"
        onActivated: {
            chat.quiet()  // also stops a reply being read aloud
            win.showHistory ? (win.showHistory = false) : win.hide()
        }
    }
    Shortcut { sequence: "Ctrl+N"; onActivated: { chat.newChat(); win.showHistory = false } }

    Rectangle {
        anchors.fill: parent
        anchors.margins: win.fullscreen ? 0 : win.pad
        radius: win.fullscreen ? 0 : 10
        color: pal.window
        border.color: Qt.alpha(pal.text, 0.15)

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: 10
            spacing: 8

            // ---------------------------------------------------- header
            RowLayout {
                Layout.fillWidth: true
                spacing: 4

                Label {
                    Layout.fillWidth: true
                    text: win.showHistory ? "Chats" : (chat.title || "New chat")
                    font.bold: true
                    elide: Text.ElideRight
                }
                ToolButton {
                    icon.name: "view-history"
                    checkable: true
                    checked: win.showHistory
                    onClicked: {
                        win.showHistory = !win.showHistory
                        if (win.showHistory) chat.refreshChats()
                    }
                    ToolTip.visible: hovered
                    ToolTip.text: "Earlier chats"
                }
                ToolButton {
                    icon.name: "list-add"
                    enabled: !chat.busy
                    onClicked: { chat.newChat(); win.showHistory = false; input.forceActiveFocus() }
                    ToolTip.visible: hovered
                    ToolTip.text: "New chat (Ctrl+N)"
                }
                ToolButton {
                    icon.name: win.fullscreen ? "view-restore" : "view-fullscreen"
                    onClicked: win.fullscreen = !win.fullscreen
                    ToolTip.visible: hovered
                    ToolTip.text: win.fullscreen ? "Exit fullscreen" : "Fullscreen"
                }
            }

            // mode toggle and this chat's cost
            RowLayout {
                Layout.fillWidth: true
                visible: !win.showHistory
                spacing: 0

                Repeater {
                    model: [
                        { mode: "quick", label: "Quick", tip: "Haiku 5.5, low effort" },
                        { mode: "normal", label: "Normal", tip: "Haiku 5.5, medium effort" },
                        { mode: "deep", label: "Deep", tip: "Sonnet 5.5, high effort (daily cap)" },
                    ]
                    delegate: ToolButton {
                        required property var modelData
                        text: modelData.label
                        checkable: true
                        checked: chat.mode === modelData.mode
                        enabled: !chat.busy
                        font.pointSize: win.smallSize
                        onClicked: chat.setMode(modelData.mode)
                        ToolTip.visible: hovered
                        ToolTip.text: modelData.tip
                    }
                }
                Item { Layout.fillWidth: true }
                Label {
                    text: chat.cost
                    opacity: 0.6
                    font.pointSize: win.smallSize
                    ToolTip.visible: costHover.hovered
                    ToolTip.text: "What this chat has cost"
                    HoverHandler { id: costHover }
                }
            }

            Label {
                Layout.fillWidth: true
                visible: !chat.daemonUp
                text: "The Kortex daemon isn't running."
                color: win.negative
                wrapMode: Text.Wrap
            }

            // ---------------------------------------------------- history
            ListView {
                id: history
                Layout.fillWidth: true
                Layout.fillHeight: true
                visible: win.showHistory
                clip: true
                model: chat.chats
                spacing: 2
                delegate: ItemDelegate {
                    required property var modelData
                    width: history.width
                    text: (modelData.title || "Untitled") + (modelData.awaiting_approval ? "  · waiting for approval" : "")
                    onClicked: { chat.openChat(modelData.id); win.showHistory = false }
                }
                Label {
                    anchors.centerIn: parent
                    visible: history.count === 0
                    text: "No chats yet"
                    opacity: 0.6
                }
            }

            // ------------------------------------------------- messages
            ListView {
                id: messages
                property bool follow: true // stay at the bottom while replies stream, unless scrolled up

                Layout.fillWidth: true
                Layout.fillHeight: true
                visible: !win.showHistory
                clip: true
                spacing: 10
                model: chat.messages
                onCountChanged: if (follow) Qt.callLater(positionViewAtEnd)
                onContentHeightChanged: if (follow) Qt.callLater(positionViewAtEnd)
                onMovementEnded: follow = atYEnd

                ScrollBar.vertical: ScrollBar {}

                Label {
                    anchors.centerIn: parent
                    width: parent.width - 40
                    visible: messages.count === 0
                    horizontalAlignment: Text.AlignHCenter
                    wrapMode: Text.Wrap
                    opacity: 0.6
                    text: "Ask anything, or try “dark mode” or “open Firefox”."
                }

                delegate: DelegateChooser {
                    role: "kind"

                    DelegateChoice {
                        roleValue: "user"
                        Item {
                            id: userMsg
                            required property string text
                            required property bool has_image
                            width: messages.width
                            implicitHeight: bubble.height
                            Rectangle {
                                id: bubble
                                anchors.right: parent.right
                                width: Math.min(userText.implicitWidth + 20, parent.width * 0.85)
                                height: userText.implicitHeight + 14
                                radius: 8
                                color: Qt.alpha(pal.highlight, 0.25)
                                Text {
                                    id: userText
                                    anchors.fill: parent
                                    anchors.margins: 7
                                    anchors.leftMargin: 10
                                    anchors.rightMargin: 10
                                    text: (userMsg.has_image ? "🖼 " : "") + userMsg.text
                                    color: pal.text
                                    font.pointSize: win.textSize
                                    wrapMode: Text.Wrap
                                }
                            }
                        }
                    }

                    DelegateChoice {
                        roleValue: "assistant"
                        TextEdit {
                            required text
                            width: messages.width
                            textFormat: TextEdit.MarkdownText
                            font.pointSize: win.textSize
                            readOnly: true
                            selectByMouse: true
                            wrapMode: TextEdit.Wrap
                            color: pal.text
                            selectionColor: pal.highlight
                            onLinkActivated: link => Qt.openUrlExternally(link)
                        }
                    }

                    DelegateChoice {
                        roleValue: "tool"
                        RowLayout {
                            id: toolRow
                            required property string tool_name
                            required property string detail
                            required property string status
                            width: messages.width
                            spacing: 6
                            opacity: 0.65
                            BusyIndicator {
                                visible: toolRow.status === "running"
                                running: visible
                                Layout.preferredWidth: 16
                                Layout.preferredHeight: 16
                            }
                            Label {
                                visible: toolRow.status !== "running"
                                text: toolRow.status === "denied" ? "✗" : "✓"
                            }
                            Label {
                                Layout.fillWidth: true
                                text: toolRow.tool_name + (toolRow.detail ? "  " + toolRow.detail : "")
                                      + (toolRow.status === "denied" ? "  (denied)" : "")
                                font.family: "monospace"
                                font.pointSize: win.smallSize
                                elide: Text.ElideRight
                            }
                        }
                    }

                    DelegateChoice {
                        roleValue: "approval"
                        Frame {
                            id: card
                            required property string detail
                            required property bool can_always
                            required property string status
                            width: messages.width

                            function takeFocus() { choices.forceActiveFocus() }

                            Component.onCompleted: if (status === "pending") {
                                win.pendingCard = card
                                Qt.callLater(takeFocus)
                            }
                            onStatusChanged: if (status !== "pending" && win.pendingCard === card) {
                                win.pendingCard = null
                                input.forceActiveFocus()
                            }
                            Component.onDestruction: if (win.pendingCard === card) win.pendingCard = null

                            TapHandler { onTapped: if (card.status === "pending") card.takeFocus() }

                            ColumnLayout {
                                anchors.fill: parent
                                spacing: 6
                                Label {
                                    text: card.status === "pending" ? "Kortex wants to run:" : "Kortex asked to run:"
                                    font.bold: true
                                }
                                Label {
                                    Layout.fillWidth: true
                                    text: card.detail
                                    font.family: "monospace"
                                    font.pointSize: win.smallSize
                                    wrapMode: Text.WrapAnywhere
                                }
                                // Left/Right picks a button, Enter presses it. Enter is ignored for
                                // the first half-second with focus, so a keystroke meant for the
                                // message box can't approve a card that just appeared.
                                RowLayout {
                                    id: choices
                                    visible: card.status === "pending"
                                    property var options: card.can_always
                                        ? [["Allow once", "once"], ["Always allow", "always"], ["Deny", "deny"]]
                                        : [["Approve", "once"], ["Deny", "deny"]]
                                    property int current: 0
                                    property bool armed: false

                                    function choose(index) {
                                        if (!chat.busy)
                                            chat.decide(options[index][1])
                                    }

                                    Keys.onLeftPressed: current = Math.max(0, current - 1)
                                    Keys.onRightPressed: current = Math.min(options.length - 1, current + 1)
                                    Keys.onReturnPressed: if (armed) choose(current)
                                    Keys.onEnterPressed: if (armed) choose(current)
                                    onActiveFocusChanged: {
                                        armed = false
                                        if (activeFocus)
                                            arming.restart()
                                    }

                                    Timer { id: arming; interval: 500; onTriggered: choices.armed = true }

                                    Repeater {
                                        model: choices.options
                                        Button {
                                            required property var modelData
                                            required property int index
                                            text: modelData[0]
                                            highlighted: index === choices.current
                                            focusPolicy: Qt.NoFocus // the keys go to the row
                                            enabled: !chat.busy
                                            onClicked: choices.choose(index)
                                        }
                                    }
                                }
                                Label {
                                    visible: choices.visible && choices.activeFocus
                                    text: "← → to choose, Enter to confirm"
                                    font.pointSize: win.smallSize
                                    opacity: 0.65
                                }
                                Label {
                                    visible: card.status !== "pending"
                                    text: card.status === "approved" ? "Approved" : "Denied"
                                    opacity: 0.65
                                }
                            }
                        }
                    }

                    DelegateChoice {
                        roleValue: "error"
                        Label {
                            required text
                            width: messages.width
                            color: win.negative
                            wrapMode: Text.Wrap
                        }
                    }
                }
            }

            // ---------------------------------------------- push-to-talk
            Label {
                Layout.fillWidth: true
                visible: chat.voiceState !== ""
                text: chat.voiceState === "listening" ? "🎙  Listening… release Meta+S to send" : "Transcribing…"
                font.bold: chat.voiceState === "listening"
                color: chat.voiceState === "listening" ? win.negative : pal.text
                horizontalAlignment: Text.AlignHCenter
            }

            // ------------------------------------------------- attachment
            RowLayout {
                Layout.fillWidth: true
                visible: !win.showHistory && chat.attachment !== ""
                spacing: 8
                Image {
                    source: chat.attachment ? "file://" + chat.attachment : ""
                    cache: false
                    asynchronous: true
                    fillMode: Image.PreserveAspectFit
                    Layout.preferredHeight: 72
                    Layout.preferredWidth: 128
                    Layout.alignment: Qt.AlignVCenter
                }
                Label {
                    Layout.fillWidth: true
                    text: "Screenshot attached. Ask about it, or press Enter for “What is this?”"
                    wrapMode: Text.Wrap
                    font.pointSize: win.smallSize
                    opacity: 0.75
                }
                ToolButton {
                    icon.name: "edit-delete-remove"
                    onClicked: chat.clearAttachment()
                    ToolTip.visible: hovered
                    ToolTip.text: "Remove the screenshot"
                }
            }

            // ------------------------------------------------------ input
            RowLayout {
                Layout.fillWidth: true
                visible: !win.showHistory
                spacing: 6

                ScrollView {
                    Layout.fillWidth: true
                    Layout.maximumHeight: 120
                    TextArea {
                        id: input
                        placeholderText: "Message Kortex"
                        wrapMode: TextEdit.Wrap
                        Keys.onReturnPressed: event => {
                            if (event.modifiers & Qt.ShiftModifier) {
                                event.accepted = false // Shift+Enter: new line
                                return
                            }
                            win.send()
                        }
                        Keys.onEnterPressed: win.send()
                    }
                }
                BusyIndicator {
                    visible: chat.busy
                    running: visible
                    Layout.preferredWidth: 24
                    Layout.preferredHeight: 24
                }
                ToolButton {
                    visible: !chat.busy
                    icon.name: "document-send"
                    enabled: input.text.trim().length > 0 || chat.attachment !== ""
                    onClicked: win.send()
                    ToolTip.visible: hovered
                    ToolTip.text: "Send (Enter)"
                }
            }
        }
    }

    function send() {
        if (chat.busy || (input.text.trim().length === 0 && chat.attachment === ""))
            return
        messages.follow = true
        chat.send(input.text)
        input.clear()
    }
}
