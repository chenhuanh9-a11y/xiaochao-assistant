import QtQuick
import QtQuick.Controls.Basic

Window {
    id: toast
    objectName: "clientToastWindow"
    visible: false
    color: "transparent"
    flags: Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus | Qt.WindowTransparentForInput
    property string notificationTitle: ""
    property string notificationMessage: ""
    property string notificationKind: "info"
    readonly property string statusKind: notificationKind === "success" || notificationKind === "warning" || notificationKind === "error" ? notificationKind : "info"
    readonly property color statusColor: statusKind === "success" ? "#17775a" : statusKind === "warning" ? "#b7791f" : statusKind === "error" ? "#b8364a" : "#526785"
    property int eventRevision: 0
    property double roundStartDeadline: 0
    property var deferredNotice: null
    property var availableArea: ({x: 0, y: 0, width: 1, height: 1})
    readonly property real inset: Math.min(14, Math.max(0, (width - 1) / 4))
    // +4 covers advance-width rounding so a line that fits is not wrapped early.
    width: Math.max(1, Math.min(480, Math.max(180, Math.ceil(Math.max(titleMetrics.advanceWidth, messageMetrics.advanceWidth)) + 62), availableArea.width - 32))
    height: Math.max(1, Math.min(Math.max(20, textBlock.implicitHeight) + 24, availableArea.height - 32))
    x: Math.round(availableArea.x + Math.max(0, (availableArea.width - width) / 2))
    y: Math.round(availableArea.y + Math.max(0, Math.min(16, availableArea.height - height)))

    function dismiss() {
        deferred.stop()
        deferredNotice = null
        roundStartDeadline = 0
        expiry.stop()
        fade.stop()
        visible = false
        opacity = 1
    }
    function present(title, message, kind) {
        var heading = String(title || ""), detail = String(message || "")
        if (!heading.trim() && !detail.trim()) return
        var remaining = roundStartDeadline - Date.now()
        // One bounded informational slot keeps a fast first-fit success from
        // replacing the start event before the player can see it. Errors,
        // warnings and ending the round always take precedence.
        if (visible && remaining > 0 && heading !== "开始本局" && heading !== "本局已结束" && heading !== "已取消准备"
                && kind !== "error" && kind !== "warning") {
            deferredNotice = {title: heading, message: detail, kind: kind}
            deferred.interval = Math.max(1, Math.ceil(remaining))
            deferred.restart()
            return
        }
        deferred.stop()
        deferredNotice = null
        // The coordinator provides a real QScreen.availableGeometry work area,
        // choosing the target screen or primary screen; never a virtual desktop.
        var area = clientCoordinator.notificationGeometry
        if (!area || !(Number(area.width) > 0) || !(Number(area.height) > 0)
                || !isFinite(Number(area.x)) || !isFinite(Number(area.y))) {
            dismiss()
            return
        }
        expiry.stop()
        fade.stop()
        availableArea = {x: Number(area.x), y: Number(area.y), width: Number(area.width), height: Number(area.height)}
        roundStartDeadline = heading === "开始本局" ? Date.now() + 900 : 0
        notificationTitle = heading
        notificationMessage = detail
        notificationKind = String(kind || "info")
        eventRevision += 1
        opacity = 1
        visible = true
        expiry.restart()
    }
    onClosing: function(event) { dismiss(); event.accepted = true }
    onVisibleChanged: if (!visible) { deferred.stop(); deferredNotice = null; roundStartDeadline = 0; expiry.stop(); fade.stop(); opacity = 1 }

    Connections {
        target: clientCoordinator
        function onNotificationRequested(title, message, kind) { toast.present(title, message, kind) }
    }
    Timer {
        id: deferred; objectName: "toastDeferred"; repeat: false
        onTriggered: {
            var notice = toast.deferredNotice
            toast.deferredNotice = null
            if (notice) toast.present(notice.title, notice.message, notice.kind)
        }
    }
    Timer { id: expiry; objectName: "toastExpiry"; interval: 3200; repeat: false; onTriggered: fade.restart() }
    NumberAnimation { id: fade; objectName: "toastFade"; target: toast; property: "opacity"; from: 1; to: 0; duration: 280; onFinished: toast.dismiss() }
    TextMetrics { id: titleMetrics; text: toast.notificationTitle; font.family: "Microsoft YaHei UI"; font.pixelSize: 13; font.bold: true }
    TextMetrics { id: messageMetrics; text: toast.notificationMessage; font.family: "Microsoft YaHei UI"; font.pixelSize: 13 }

    Rectangle {
        anchors.fill: parent; radius: 12; color: "#ffffff"; border.color: "#d6e0ef"; clip: true
        // Faint status wash behind the icon column ties the color to the
        // message without tinting the text area.
        Rectangle {
            width: Math.min(parent.width, toast.inset + 34); height: parent.height
            color: toast.statusColor; opacity: .07
        }
        Rectangle {
            objectName: "toastStatusAccent"
            width: 4; height: parent.height; color: toast.statusColor
        }
        Rectangle {
            id: statusIcon
            objectName: "toastStatusIcon"
            visible: toast.width >= 120
            x: toast.inset; y: (parent.height - height) / 2; width: 20; height: 20; radius: 10
            color: toast.statusColor
            Canvas {
                id: statusGlyph; objectName: "toastStatusGlyph"
                anchors.centerIn: parent; width: 16; height: 16
                readonly property string iconName: toast.statusKind === "success" ? "check" : toast.statusKind === "error" ? "cross" : toast.statusKind === "warning" ? "warning" : "info"
                onPaint: {
                    var ctx = getContext("2d")
                    ctx.reset(); ctx.strokeStyle = "white"; ctx.fillStyle = "white"
                    ctx.lineWidth = 1.8; ctx.lineCap = "round"; ctx.lineJoin = "round"
                    ctx.beginPath()
                    if (iconName === "check") {
                        ctx.moveTo(4, 8); ctx.lineTo(7, 11); ctx.lineTo(12, 5)
                    } else if (iconName === "cross") {
                        ctx.moveTo(5, 5); ctx.lineTo(11, 11); ctx.moveTo(11, 5); ctx.lineTo(5, 11)
                    } else if (iconName === "warning") {
                        ctx.moveTo(8, 4); ctx.lineTo(8, 9)
                    } else {
                        ctx.moveTo(8, 7); ctx.lineTo(8, 12)
                    }
                    ctx.stroke()
                    if (iconName === "warning" || iconName === "info") {
                        ctx.beginPath(); ctx.arc(8, iconName === "warning" ? 12 : 4, 0.9, 0, Math.PI * 2); ctx.fill()
                    }
                }
                onIconNameChanged: requestPaint()
            }
        }
        Column {
            id: textBlock
            x: toast.inset + (statusIcon.visible ? 30 : 0)
            y: Math.max(0, (parent.height - height) / 2)
            width: Math.max(1, parent.width - x - toast.inset)
            spacing: titleLabel.visible && messageLabel.visible ? 3 : 0
            Label { id: titleLabel; objectName: "toastTitle"; width: parent.width; visible: text !== ""; text: toast.notificationTitle; textFormat: Text.PlainText; color: "#142b4b"; font.family: "Microsoft YaHei UI"; font.pixelSize: 13; font.bold: true; wrapMode: Text.WordWrap }
            Label { id: messageLabel; objectName: "toastMessage"; width: parent.width; visible: text !== ""; text: toast.notificationMessage; textFormat: Text.PlainText; color: titleLabel.visible ? "#354f75" : "#142b4b"; font.family: "Microsoft YaHei UI"; font.pixelSize: 13; wrapMode: Text.WordWrap }
        }
    }
}
