import QtQuick
import QtQuick.Controls.Basic

// Shared check box: rounded square, blue fill with a drawn white tick when
// checked (no font glyph, so it looks the same with any system font).
CheckBox {
    id: control
    hoverEnabled: true
    HoverHandler { cursorShape: control.enabled ? Qt.PointingHandCursor : Qt.ArrowCursor }
    font.family: "Microsoft YaHei UI"; font.pixelSize: 13
    spacing: 9
    indicator: Rectangle {
        implicitWidth: 20; implicitHeight: 20
        x: control.leftPadding
        y: control.topPadding + (control.availableHeight - height) / 2
        radius: 6
        color: !control.enabled ? (control.checked ? "#b9c6dc" : "#f2f4f8")
            : control.checked ? (control.down ? "#1d4cc4" : control.hovered ? "#2559dc" : "#2f66eb")
            : control.down ? "#e3ebfd" : control.hovered ? "#f3f7ff" : "white"
        border.width: control.checked && !control.activeFocus ? 0 : control.activeFocus ? 2 : 1.5
        border.color: control.activeFocus ? (control.checked ? "#a9c1f7" : "#2f66eb")
            : !control.enabled ? "#d6dde8" : control.hovered ? "#6f8fd6" : "#a9bad6"
        Behavior on color { ColorAnimation { duration: 110 } }
        // Tick: short and long stroke meeting at the bottom, rotated 45 degrees.
        Item {
            anchors.centerIn: parent; anchors.verticalCenterOffset: -1
            width: 10; height: 10; rotation: 45
            visible: control.checked
            Rectangle { x: 3; y: 6; width: 3.5; height: 2; radius: 1; color: "white" }
            Rectangle { x: 5; y: 0; width: 2; height: 8; radius: 1; color: "white" }
        }
    }
    contentItem: Text {
        leftPadding: control.indicator.width + control.spacing
        text: control.text; font: control.font
        color: control.enabled ? "#183a73" : "#8491a7"
        wrapMode: Text.WordWrap; verticalAlignment: Text.AlignVCenter
    }
}
