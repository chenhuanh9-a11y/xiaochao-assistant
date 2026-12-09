import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Window {
    palette: ClientPalette {}
    id: reference
    objectName: "clientReferenceWindow"
    title: "星图 · " + (referenceData.title || "参考地图")
    visible: false
    // Applied by the owner after image/screen changes; never a preference writer.
    property var restoredGeometry: ({})
    readonly property real preferredWidth: Math.round(520 * preferences.sheetScale)
    readonly property real preferredHeight: Math.round(preferredWidth * (mapImage.implicitWidth > 0 ? mapImage.implicitHeight / mapImage.implicitWidth : 1)) + (editing ? 58 : 0)
    width: restoredGeometry.width > 0 ? restoredGeometry.width : preferredWidth
    height: restoredGeometry.height > 0 ? restoredGeometry.height : preferredHeight
    readonly property real requestedX: preferences.sheetPosition ? preferences.sheetPosition[0] : 420
    readonly property real requestedY: preferences.sheetPosition ? preferences.sheetPosition[1] : 100
    x: typeof restoredGeometry.x === "number" && isFinite(restoredGeometry.x) ? restoredGeometry.x : requestedX
    y: typeof restoredGeometry.y === "number" && isFinite(restoredGeometry.y) ? restoredGeometry.y : requestedY
    onRequestedXChanged: scheduleReport()
    onRequestedYChanged: scheduleReport()
    readonly property bool hasRequestedPosition: !!preferences.sheetPosition
    onHasRequestedPositionChanged: scheduleReport()
    color: "transparent"
    flags: Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus
    readonly property var preferences: settingsService.values
    readonly property var referenceData: clientCoordinator.referenceData
    readonly property bool editing: clientCoordinator.referenceEditing
    readonly property bool previewOnly: referenceData.previewOnly === true
    function reportSurface() {
        if (!clientCoordinator || typeof clientCoordinator.reportPresentation !== "function") return
        var labels = ["empty", "ready", "loading", "error"]
        clientCoordinator.reportPresentation("reference", {visible: visible,
            imageStatus: labels[mapImage.status] || "unknown", materialReady: mapImage.status === Image.Ready,
            playerStatus: clientCoordinator.playerTracker ? clientCoordinator.playerTracker.statusReason : "",
            effectiveOpacity: opacity * mapImage.opacity, geometry: [x,y,width,height],
            paintedSize: [mapImage.paintedWidth, mapImage.paintedHeight],
            preferredSize: [preferredWidth, preferredHeight], previewOnly: previewOnly})
    }
    function scheduleReport() { Qt.callLater(reportSurface) }
    onVisibleChanged: scheduleReport()
    onReferenceDataChanged: scheduleReport()
    onWidthChanged: scheduleReport()
    onHeightChanged: scheduleReport()
    onXChanged: scheduleReport()
    onYChanged: scheduleReport()
    onPreferredWidthChanged: scheduleReport()
    onPreferredHeightChanged: scheduleReport()
    onClosing: function(event) {
        event.accepted = clientCoordinator.closeReady
        if (!event.accepted) clientCoordinator.hideReference()
    }

    Item {
        anchors.fill: parent
        Image {
            id: mapImage
            objectName: "clientReferenceImage"
            anchors.left: parent.left; anchors.right: parent.right; anchors.top: parent.top
            anchors.bottom: editingToolbar.top
            source: reference.referenceData.imageUrl || ""
            asynchronous: true
            fillMode: Image.PreserveAspectFit
            opacity: reference.editing ? Math.max(0.4, reference.preferences.referenceOpacity) : reference.preferences.referenceOpacity
            onStatusChanged: reference.scheduleReport()
            onOpacityChanged: reference.scheduleReport()
            Item {
                id: playerMarker
                objectName: "livePlayerMarker"
                readonly property var point: clientCoordinator.playerTracker ? clientCoordinator.playerTracker.value : ({})
                visible: mapImage.status === Image.Ready && !reference.previewOnly && !reference.editing
                         && point.u !== undefined
                z: 20
                x: (mapImage.width-mapImage.paintedWidth)/2 + (point.u || 0)*mapImage.paintedWidth
                y: (mapImage.height-mapImage.paintedHeight)/2 + (point.v || 0)*mapImage.paintedHeight
                rotation: point.heading || 0
                Rectangle {
                    x: -12; y: -12; width: 24; height: 24; radius: 12
                    color: "#6647f5ff"; border.color: "#996ffaff"
                }
                Canvas {
                    visible: playerMarker.point.heading !== undefined
                    x: -9; y: -21; width: 18; height: 18
                    onPaint: {
                        var ctx = getContext("2d")
                        ctx.clearRect(0, 0, width, height)
                        ctx.beginPath()
                        ctx.moveTo(9, 2); ctx.lineTo(16, 16); ctx.lineTo(2, 16); ctx.closePath()
                        ctx.fillStyle = "#ffda55"; ctx.fill()
                        ctx.strokeStyle = "#102331"; ctx.lineWidth = 2; ctx.stroke()
                    }
                }
                Rectangle {
                    x: -8; y: -8; width: 16; height: 16; radius: 8
                    color: "#43f5ff"; border.width: 2; border.color: "#102331"
                }
            }
        }
        Label {
            objectName: "referencePreviewBadge"
            anchors.left: mapImage.left; anchors.right: mapImage.right; anchors.top: mapImage.top
            visible: reference.previewOnly || reference.referenceData.provisional === true
            text: reference.previewOnly ? "位置预览（不参与识别）" : (reference.referenceData.s1CandidateReference === true || reference.referenceData.season !== "s0") ? "静态参考" : "暂选地图｜组内确认中"
            color: reference.previewOnly ? "#ffffff" : "#ffd773"; padding: 5; font.pixelSize: 14
            background: Rectangle { color: reference.previewOnly ? "#234b63" : "#2d230c" }
        }
        MouseArea {
            anchors.fill: mapImage
            enabled: reference.editing
            acceptedButtons: Qt.LeftButton
            function report(phase, mouse) {
                var point = mapToGlobal(mouse.x, mouse.y)
                clientCoordinator.referencePointer(phase, point.x, point.y)
            }
            onPressed: function(mouse) { report("press", mouse) }
            onPositionChanged: function(mouse) { if (pressed) report("move", mouse) }
            onReleased: function(mouse) { report("release", mouse) }
            onCanceled: clientCoordinator.cancelReferenceEdit()
        }
        Rectangle {
            id: editingToolbar
            anchors.left: parent.left; anchors.right: parent.right; anchors.bottom: parent.bottom
            height: reference.editing ? 58 : 0
            visible: reference.editing
            color: "#edf3fd"; radius: 8; border.color: "#cbd9ed"
            RowLayout {
                anchors.fill: parent; anchors.margins: 10; spacing: 6
                Label { text: "拖动 · " + (reference.referenceData.title || "参考图") + " " + (reference.referenceData.floor || ""); color: "#354f75"; font.family: "Microsoft YaHei UI"; font.pixelSize: 12; Layout.fillWidth: true; elide: Text.ElideRight }
                AppButton { text: "完成"; primary: true; implicitWidth: 58; onClicked: clientCoordinator.finishReferenceEdit() }
                AppButton { text: "取消"; implicitWidth: 58; onClicked: clientCoordinator.cancelReferenceEdit() }
            }
        }
        Label {
            anchors.centerIn: mapImage
            visible: reference.editing && mapImage.status !== Image.Ready
            text: mapImage.status === Image.Error ? "参考图读取失败，请重新选择图层。" : "正在读取参考图…"
            color: "#354f75"; font.pixelSize: 13; padding: 12
            background: Rectangle { color: "#edf3fd"; radius: 8 }
        }
    }
}
