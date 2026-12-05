import QtQuick
import QtQuick.Controls.Basic

// Shared button. Variants: default (blue-tinted chip), primary (solid blue with
// a soft drop shadow), selected (deeper tint and outline), inverse/onColor for
// blue surfaces. Disabled reads as a hollow grey chip so it is never mistaken
// for an available action. Tokens: DESIGN.md "button-*".
Button {
    id: control
    property bool primary: false
    property bool selected: false
    // On a blue surface: white chip with blue text (inverse) or a translucent
    // white chip with white text (onColor).
    property bool inverse: false
    property bool onColor: false
    implicitHeight: 38
    implicitWidth: Math.max(74, label.implicitWidth + 28 + (iconImage.visible ? 24 : 0))
    font.family: "Microsoft YaHei UI"
    font.pixelSize: 13
    font.bold: true
    focusPolicy: Qt.StrongFocus
    hoverEnabled: true
    HoverHandler { cursorShape: control.enabled ? Qt.PointingHandCursor : Qt.ArrowCursor }
    padding: 12
    contentItem: Item {
        implicitWidth: label.implicitWidth + (iconImage.visible ? 24 : 0)
        implicitHeight: Math.max(label.implicitHeight, iconImage.visible ? 18 : 0)
        Row {
            anchors.centerIn: parent; anchors.verticalCenterOffset: control.down ? 1 : 0; spacing: iconImage.visible ? 6 : 0
            Image { id: iconImage; visible: source.toString().length > 0; source: control.icon.source; width: visible ? 18 : 0; height: 18; anchors.verticalCenter: parent.verticalCenter; sourceSize.width: 36; sourceSize.height: 36; opacity: control.enabled ? 1 : .4 }
            Text {
                id: label
                text: control.text; font: control.font
                color: control.onColor ? (control.enabled ? "white" : "#c9d8ff")
                    : !control.enabled ? "#97a2b5"
                    : control.primary ? "white"
                    : control.selected ? "#1a46b8" : "#1f50cc"
                horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
            }
        }
    }
    background: Rectangle {
        id: face
        radius: 10
        color: control.onColor ? (control.down ? "#40ffffff" : control.hovered ? "#33ffffff" : "#24ffffff")
            : control.inverse && control.enabled ? (control.down ? "#dfe8ff" : control.hovered ? "#f1f5ff" : "white")
            : !control.enabled ? "#f2f4f8"
            : control.primary ? (control.down ? "#1d4cc4" : control.hovered ? "#2559dc" : "#2f66eb")
            : control.down ? "#cfdcfb" : control.selected ? "#d9e5ff" : control.hovered ? "#dde7fd" : "#e9effd"
        border.width: control.activeFocus ? 2 : control.selected ? 1 : !control.enabled && !control.onColor ? 1 : 0
        border.color: control.activeFocus ? "#2f66eb" : control.selected ? "#7f9ff0" : "#e1e6ef"
        Behavior on color { ColorAnimation { duration: 110 } }
        // Soft lift under enabled primary buttons only (z < 0 paints behind
        // the face); no blur effect, so it costs two plain rectangles.
        Rectangle {
            z: -1
            visible: control.primary && control.enabled && !control.onColor && !control.inverse
            x: 1; y: control.down ? 1 : 3; width: parent.width - 2; height: parent.height - 1
            radius: face.radius; color: "#2f66eb"; opacity: control.hovered ? .28 : .18
        }
        // A one-pixel top highlight gives the solid primary face some depth.
        Rectangle {
            visible: control.primary && control.enabled && !control.down && !control.onColor && !control.inverse
            x: face.radius / 2; y: 1; width: parent.width - face.radius; height: 1
            color: "#ffffff"; opacity: .22
        }
    }
}
