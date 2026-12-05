import QtQuick
import QtQuick.Controls.Basic

// Shared multi-line input; matches AppTextField.
TextArea {
    id: control
    padding: 10; leftPadding: 12; rightPadding: 12
    font.family: "Microsoft YaHei UI"; font.pixelSize: 13
    color: enabled ? "#142b4b" : "#62738c"
    placeholderTextColor: "#62738c"
    selectionColor: "#668eed"; selectedTextColor: "#142b4b"
    selectByMouse: true
    hoverEnabled: true
    wrapMode: TextEdit.Wrap
    background: Rectangle {
        radius: 10
        color: !control.enabled ? "#edf1f6" : control.activeFocus ? "white" : control.hovered ? "#f4f7fd" : "#f8fafd"
        border.width: control.activeFocus ? 1.5 : 1
        border.color: control.activeFocus ? "#2f66eb" : control.hovered && control.enabled ? "#b9c9e4" : "#d6e0ef"
        Behavior on border.color { ColorAnimation { duration: 110 } }
    }
}
