import QtQuick
import QtQuick.Controls.Basic

// Shared menu row for AppMenu.
MenuItem {
    id: control
    implicitHeight: 34
    leftPadding: 12; rightPadding: 12
    font.family: "Microsoft YaHei UI"; font.pixelSize: 13
    hoverEnabled: true
    contentItem: Text {
        text: control.text; font: control.font
        color: !control.enabled ? "#97a2b5" : control.highlighted ? "#1f50cc" : "#142b4b"
        verticalAlignment: Text.AlignVCenter; elide: Text.ElideRight
    }
    background: Rectangle {
        implicitWidth: 170
        radius: 7
        color: control.down && control.enabled ? "#dce6fc" : control.highlighted && control.enabled ? "#eef3fe" : "transparent"
    }
}
