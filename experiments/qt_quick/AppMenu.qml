import QtQuick
import QtQuick.Controls.Basic

// Shared pop-up menu surface: white rounded card with a soft edge. Use with
// AppMenuItem so rows get the same hover and disabled states.
Menu {
    id: control
    padding: 5
    implicitWidth: Math.max(180, contentItem ? contentItem.implicitWidth + leftPadding + rightPadding : 180)
    background: Rectangle {
        implicitWidth: 180
        radius: 10; color: "white"; border.color: "#d6e0ef"
        Rectangle { z: -1; x: 0; y: 3; width: parent.width; height: parent.height; radius: parent.radius; color: "#18142b4b" }
    }
}
