//@ pragma Env QS_NO_RELOAD_POPUP=1
//@ pragma Env QT_QUICK_CONTROLS_STYLE=Basic
// Dictation overlay: a pill at the bottom centre of the focused monitor showing a live
// spectrum while recording. Spawned per dictation by dictate.py (`qs -p .../shell.qml`),
// so it is a separate quickshell instance that never touches the main shell.
// Reads JSON lines from $DICTATE_FIFO:  {"s":"listening"} {"b":[16 floats],"t":1.2}
// {"s":"transcribing"} {"s":"done"} {"s":"empty"|"error","msg":"..."} {"s":"cancelled"}
// Left click = stop & transcribe, right click = cancel.
import QtQuick
import Quickshell
import Quickshell.Io
import Quickshell.Wayland
import Quickshell.Hyprland

ShellRoot {
    id: root

    readonly property string fifo: Quickshell.env("DICTATE_FIFO") ?? ""
    readonly property string ownerPid: Quickshell.env("DICTATE_PID") ?? ""
    readonly property int bottomMargin: parseInt(Quickshell.env("DICTATE_MARGIN") ?? "56") || 56

    property string phase: "starting" // starting|listening|transcribing|done|empty|error|cancelled
    property string message: ""
    property real elapsed: 0
    property var bands: new Array(16).fill(0)
    property bool closing: false

    // ---- theme: matugen-style colors.json ($DICTATE_COLORS) when present, sane dark fallback otherwise
    property var palette: ({})
    readonly property color cBg: palette.surface_container ?? "#211f21"
    readonly property color cFg: palette.on_surface ?? "#e5e1e3"
    readonly property color cMuted: palette.on_surface_variant ?? "#c9c5ca"
    readonly property color cAccent: palette.primary ?? "#c8bfff"
    readonly property color cRec: palette.error ?? "#ffb4ab"
    readonly property color cBorder: palette.outline_variant ?? "#48454e"

    FileView {
        path: Quickshell.env("DICTATE_COLORS") ?? ""
        blockLoading: true
        onLoaded: {
            try { root.palette = JSON.parse(text()); } catch (e) {}
        }
    }

    // ---- message stream from dictate.py
    Process {
        running: root.fifo !== ""
        command: ["cat", root.fifo]
        stdout: SplitParser {
            onRead: line => root.handle(line)
        }
        onExited: root.close()
    }

    function handle(line) {
        let m;
        try { m = JSON.parse(line); } catch (e) { return; }
        if (m.b) {
            root.bands = m.b;
            root.elapsed = m.t ?? root.elapsed;
            if (root.phase === "starting") root.phase = "listening";
        }
        if (m.s) {
            root.phase = m.s;
            root.message = m.msg ?? "";
            if (m.s === "cancelled") root.close();
        }
    }

    function close() {
        if (root.closing) return;
        root.closing = true;
        quitTimer.start();
    }

    function signalOwner(sig) {
        if (root.ownerPid !== "") Quickshell.execDetached(["kill", sig, root.ownerPid]);
    }

    Timer {
        id: quitTimer
        interval: 220
        onTriggered: Qt.quit()
    }
    Timer { // safety net: never outlive the dictation process
        interval: 180000
        running: true
        onTriggered: Qt.quit()
    }

    PanelWindow {
        id: win
        screen: Quickshell.screens.find(s => s.name === Hyprland.focusedMonitor?.name) ?? Quickshell.screens[0]
        anchors.bottom: true
        margins.bottom: root.bottomMargin
        exclusiveZone: 0
        implicitWidth: 340
        implicitHeight: 72
        color: "transparent"
        WlrLayershell.namespace: "dictate"
        WlrLayershell.layer: WlrLayer.Overlay
        WlrLayershell.keyboardFocus: WlrKeyboardFocus.None // never steal focus from the text box
        mask: Region { item: pill }

        Rectangle {
            id: pill
            anchors.centerIn: parent
            height: 44
            radius: height / 2
            width: {
                switch (root.phase) {
                case "transcribing": return 172;
                case "done": return 92;
                case "empty":
                case "error": return Math.min(330, msg.implicitWidth + 64);
                default: return 252;
                }
            }
            color: Qt.rgba(root.cBg.r, root.cBg.g, root.cBg.b, 0.94)
            border.width: 1
            border.color: Qt.rgba(root.cBorder.r, root.cBorder.g, root.cBorder.b, 0.8)
            clip: true

            opacity: root.closing ? 0 : 1
            scale: root.closing ? 0.9 : 1
            Behavior on width { NumberAnimation { duration: 180; easing.type: Easing.OutCubic } }
            Behavior on opacity { NumberAnimation { duration: 180 } }
            Behavior on scale { NumberAnimation { duration: 180; easing.type: Easing.OutCubic } }

            // entrance
            transform: Translate { id: lift; y: 14 }
            Component.onCompleted: enter.start()
            ParallelAnimation {
                id: enter
                NumberAnimation { target: lift; property: "y"; from: 14; to: 0; duration: 200; easing.type: Easing.OutCubic }
                NumberAnimation { target: pill; property: "opacity"; from: 0; to: 1; duration: 160 }
            }

            // status dot: pulsing red while recording, accent while working
            Rectangle {
                id: dot
                visible: root.phase !== "empty" && root.phase !== "error"
                width: 10; height: 10; radius: 5
                anchors.left: parent.left
                anchors.leftMargin: 17
                anchors.verticalCenter: parent.verticalCenter
                color: root.phase === "listening" || root.phase === "starting" ? root.cRec : root.cAccent
                SequentialAnimation on opacity {
                    running: root.phase !== "done"
                    loops: Animation.Infinite
                    NumberAnimation { to: 0.35; duration: 600; easing.type: Easing.InOutSine }
                    NumberAnimation { to: 1; duration: 600; easing.type: Easing.InOutSine }
                }
            }

            // spectrum: 16 bands mirrored around the centre (low freqs in the middle)
            Row {
                id: bars
                visible: root.phase === "listening" || root.phase === "starting" || root.phase === "transcribing"
                anchors.centerIn: parent
                anchors.horizontalCenterOffset: root.phase === "transcribing" ? 6 : -2
                spacing: 3
                property real wave: 0
                NumberAnimation on wave {
                    running: root.phase === "transcribing"
                    from: 0; to: Math.PI * 2; duration: 900; loops: Animation.Infinite
                }
                Repeater {
                    model: root.phase === "transcribing" ? 16 : 32
                    Rectangle {
                        required property int index
                        readonly property int n: root.phase === "transcribing" ? 16 : 32
                        readonly property real level: root.phase === "transcribing"
                            ? 0.18 + 0.22 * (0.5 + 0.5 * Math.sin(bars.wave - index * 0.55))
                            : (root.bands[Math.floor(Math.abs(index - (n - 1) / 2))] ?? 0)
                        width: 3
                        radius: 1.5
                        height: 3 + level * 26
                        anchors.verticalCenter: parent.verticalCenter
                        color: root.phase === "transcribing" ? root.cAccent : root.cFg
                        opacity: 0.45 + 0.55 * level
                        Behavior on height { NumberAnimation { duration: 70 } }
                    }
                }
            }

            Text {
                id: clock
                visible: root.phase === "listening" || root.phase === "starting"
                anchors.right: parent.right
                anchors.rightMargin: 16
                anchors.verticalCenter: parent.verticalCenter
                text: Math.floor(root.elapsed / 60) + ":" + String(Math.floor(root.elapsed % 60)).padStart(2, "0")
                color: root.cMuted
                font.pixelSize: 12
                font.family: "monospace"
            }

            Text {
                visible: root.phase === "done"
                anchors.centerIn: parent
                anchors.horizontalCenterOffset: 10
                text: "✓"
                color: root.cAccent
                font.pixelSize: 18
                font.bold: true
            }

            Text {
                id: msg
                visible: root.phase === "empty" || root.phase === "error"
                anchors.centerIn: parent
                width: Math.min(implicitWidth, 290)
                elide: Text.ElideRight
                text: root.message || (root.phase === "error" ? "Something went wrong" : "No speech heard")
                color: root.phase === "error" ? root.cRec : root.cMuted
                font.pixelSize: 13
            }

            MouseArea {
                anchors.fill: parent
                acceptedButtons: Qt.LeftButton | Qt.RightButton
                cursorShape: Qt.PointingHandCursor
                onClicked: mouse => root.signalOwner(mouse.button === Qt.RightButton ? "-USR2" : "-USR1")
            }
        }
    }
}
