import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import QtQuick.Window

ColumnLayout {
    id: editor
    objectName: "referencePreviewEditor"
    required property var preferences
    property real heightToWidth: 1
    readonly property var monitor: settingsService.referencePreviewScreen(Screen.name)
    property rect desktop: monitor ? monitor.geometry : Qt.rect(Screen.virtualX, Screen.virtualY, Screen.width, Screen.height)
    property rect workArea: monitor ? monitor.availableGeometry : desktop
    property real pixelRatio: Screen.devicePixelRatio
    readonly property real mapWidth: Math.round(520 * preferences.sheetScale)
    readonly property real mapHeight: Math.max(1, Math.round(mapWidth * heightToWidth))
    readonly property rect placement: settingsService.referencePreviewRect(
        preferences.sheetPosition, mapWidth, mapHeight, workArea)
    readonly property real factor: desktop.width > 0 ? desktopFrame.width / desktop.width : 0
    Layout.fillWidth: true
    spacing: 8

    function place(globalX, globalY) {
        const bounded = settingsService.referencePreviewRect([globalX, globalY], mapWidth, mapHeight, workArea)
        settingsService.setReferencePreviewPosition(Math.round(bounded.x), Math.round(bounded.y))
    }

    RowLayout {
        Layout.fillWidth: true
        Label { text: "定点地图位置"; color: "#183a73"; font.bold: true; Layout.fillWidth: true }
        Label {
            objectName: "referenceScreenResolution"
            text: Math.round(editor.desktop.width * editor.pixelRatio) + " × " + Math.round(editor.desktop.height * editor.pixelRatio)
            color: "#526785"
        }
    }
    Item {
        Layout.fillWidth: true
        implicitHeight: Math.min(230, width * editor.desktop.height / Math.max(1, editor.desktop.width))
        Rectangle {
            id: desktopFrame
            objectName: "referencePreviewDesktop"
            anchors.centerIn: parent
            width: Math.min(parent.width, parent.height * editor.desktop.width / Math.max(1, editor.desktop.height))
            height: width * editor.desktop.height / Math.max(1, editor.desktop.width)
            color: "#e7eef5"; border.color: "#a6b9cc"; clip: true
            Rectangle {
                id: tile
                objectName: "referencePreviewMap"
                x: (editor.placement.x - editor.desktop.x) * editor.factor
                y: (editor.placement.y - editor.desktop.y) * editor.factor
                width: editor.placement.width * editor.factor
                height: editor.placement.height * editor.factor
                color: "transparent"; border.color: "#607c92"
                Canvas {
                    objectName: "referencePreviewArtwork"
                    anchors.fill: parent
                    opacity: editor.preferences.referenceOpacity
                    onPaint: {
                        const ctx = getContext("2d")
                        ctx.save()
                        ctx.scale(width / 100, height / 100)
                        ctx.fillStyle = "#233b50"; ctx.fillRect(0, 0, 100, 100)
                        ctx.strokeStyle = "#dcebf3"; ctx.lineWidth = 2.5
                        ctx.strokeRect(10, 12, 40, 27); ctx.strokeRect(63, 12, 24, 49)
                        ctx.strokeRect(15, 57, 24, 28); ctx.strokeRect(52, 72, 35, 13)
                        ctx.beginPath(); ctx.moveTo(28, 40); ctx.lineTo(28, 49)
                        ctx.lineTo(68, 49); ctx.stroke()
                        ctx.fillStyle = "#4df4e5"; ctx.beginPath()
                        ctx.arc(49, 49, 5, 0, 2 * Math.PI); ctx.fill()
                        ctx.restore()
                    }
                }
                MouseArea {
                    objectName: "referencePreviewDragArea"
                    anchors.fill: parent
                    preventStealing: true
                    cursorShape: pressed ? Qt.ClosedHandCursor : Qt.OpenHandCursor
                    property point offset
                    onPressed: function(mouse) { offset = Qt.point(mouse.x, mouse.y) }
                    function moveMap(mouse) {
                        if (editor.factor <= 0) return
                        const p = mapToItem(desktopFrame, mouse.x, mouse.y)
                        editor.place(editor.desktop.x + (p.x - offset.x) / editor.factor,
                                     editor.desktop.y + (p.y - offset.y) / editor.factor)
                    }
                    onPositionChanged: function(mouse) { if (pressed) moveMap(mouse) }
                    onReleased: function(mouse) { moveMap(mouse) }
                }
            }
        }
    }
    RowLayout {
        Layout.fillWidth: true
        Label {
            Layout.fillWidth: true; wrapMode: Text.WordWrap; color: "#526785"
            text: "拖动地图调整位置\n位置 (" + Math.round(editor.placement.x) + ", " + Math.round(editor.placement.y)
                + ") · 大小 " + Math.round(editor.placement.width) + " × " + Math.round(editor.placement.height)
                + (editor.pixelRatio === 1 ? " px" : " 逻辑像素")
        }
        AppButton {
            objectName: "centerReferencePreview"
            text: "水平居中"
            onClicked: editor.place(editor.workArea.x + (editor.workArea.width - editor.placement.width) / 2,
                                    editor.placement.y)
        }
    }
}
