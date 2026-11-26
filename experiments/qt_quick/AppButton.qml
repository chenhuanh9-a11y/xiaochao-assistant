import QtQuick
import QtQuick.Controls.Basic

Button {
    id: control
    property bool primary: false
    property bool selected: false
    // Visual hierarchy variants: "" (default soft tint), "outline" (white tool button),
    // "segment" (compact mode toggle), "tab" (segmented view switch), "danger" (destructive), "ghost" (subtle).
    property string variant: ""
    // On a blue surface: white chip with blue text (inverse) or a translucent
    // white chip with white text (onColor).
    property bool inverse: false
    property bool onColor: false
    implicitHeight: variant === "tab" ? 32 : 38
    implicitWidth: Math.max(variant === "tab" ? 84 : 74, label.implicitWidth + (variant === "tab" ? 24 : 28) + (iconImage.visible ? 24 : 0))
    font.family: "Microsoft YaHei UI"
    font.pixelSize: 13
    font.bold: primary || selected || variant === "" || variant === "segment"
    focusPolicy: Qt.StrongFocus
    hoverEnabled: true
    HoverHandler { cursorShape: control.enabled ? Qt.PointingHandCursor : Qt.ArrowCursor }
    padding: variant === "tab" ? 8 : 12
    contentItem: Item {
        implicitWidth: label.implicitWidth + (iconImage.visible ? 24 : 0)
        implicitHeight: Math.max(label.implicitHeight, iconImage.visible ? 18 : 0)
        Row {
            anchors.centerIn: parent; anchors.verticalCenterOffset: control.down ? 1 : 0; spacing: iconImage.visible ? 6 : 0
            Image { id: iconImage; visible: source.toString().length > 0; source: control.icon.source; width: visible ? 18 : 0; height: 18; anchors.verticalCenter: parent.verticalCenter; sourceSize.width: 36; sourceSize.height: 36; opacity: control.enabled ? 1 : .45 }
            Text {
                id: label
                text: control.text; font: control.font
                color: control.onColor ? (control.enabled ? "white" : "#c9d8ff")
                    : !control.enabled ? "#8491a7"
                    : control.primary ? "white"
                    : control.variant === "danger" ? "#c03242"
                    : control.variant === "segment" ? (control.selected ? "white" : "#42597a")
                    : control.variant === "tab" ? (control.selected ? "#1f50cc" : "#4c6282")
                    : control.variant === "outline" ? (control.selected ? "#1f50cc" : "#2c4469")
                    : control.variant === "ghost" ? (control.selected ? "#1f50cc" : "#4c6282")
                    : "#1f50cc"
                horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
            }
        }
    }
    background: Rectangle {
        radius: control.variant === "tab" ? 8 : 10
        color: control.onColor ? (control.down ? "#40ffffff" : control.hovered ? "#33ffffff" : "#24ffffff")
            : control.inverse && control.enabled ? (control.down ? "#dfe8ff" : control.hovered ? "#f1f5ff" : "white")
            : !control.enabled ? (control.variant === "tab" ? "transparent" : "#eef1f6")
            : control.primary ? (control.down ? "#1a46b8" : control.hovered ? "#1f50cc" : "#2f66eb")
            : control.variant === "danger" ? (control.down ? "#f7d4d8" : control.hovered ? "#fbe4e7" : "#fdf2f3")
            : control.variant === "segment" ? (control.selected ? (control.down ? "#1a46b8" : "#2f66eb") : control.down ? "#dfe8f9" : control.hovered ? "#eef3fc" : "white")
            : control.variant === "tab" ? (control.selected ? "white" : control.down ? "#dce5f4" : control.hovered ? "#eef3fb" : "transparent")
            : control.variant === "outline" ? (control.down ? "#e3ecff" : control.selected ? "#edf3ff" : control.hovered ? "#f4f7fe" : "white")
            : control.variant === "ghost" ? (control.down ? "#dce6f8" : control.hovered ? "#edf2fb" : "transparent")
            : control.down ? "#d3e0fb" : control.selected ? "#dce8ff" : control.hovered ? "#e0e9fd" : "#eaf0fd"
        border.width: control.activeFocus ? 2
            : control.variant === "danger" && control.enabled ? 1
            : control.variant === "outline" ? 1
            : control.variant === "segment" ? (control.selected ? 0 : 1)
            : control.variant === "tab" ? (control.selected ? 1 : 0)
            : control.selected ? 1 : 0
        border.color: control.activeFocus ? "#2f66eb"
            : control.variant === "danger" ? "#f1bcc2"
            : control.variant === "outline" ? (control.selected ? "#8eaaf0" : "#cfd9ea")
            : control.variant === "segment" ? "#cfd9ea"
            : control.variant === "tab" ? "#d5e0f2"
            : "#8eaaf0"
        Behavior on color { ColorAnimation { duration: 110 } }
    }
}
