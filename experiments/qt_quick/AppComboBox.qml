import QtQuick
import QtQuick.Controls.Basic

// Shared drop-down: same field shape as AppTextField, a single drawn chevron
// and a white rounded list. Keeps every Basic ComboBox behavior (keyboard,
// wheel, textRole/valueRole); only the painting differs.
ComboBox {
    id: control
    implicitHeight: 38
    leftPadding: 12; rightPadding: 36
    font.family: "Microsoft YaHei UI"; font.pixelSize: 13
    hoverEnabled: true
    HoverHandler { cursorShape: control.enabled ? Qt.PointingHandCursor : Qt.ArrowCursor }
    background: Rectangle {
        implicitWidth: 140
        radius: 10
        color: !control.enabled ? "#edf1f6" : control.down || control.popup.visible ? "#eef3fe" : control.hovered ? "#f4f7fd" : "#f8fafd"
        border.width: control.visualFocus || control.popup.visible ? 1.5 : 1
        border.color: control.visualFocus || control.popup.visible ? "#2f66eb" : control.hovered && control.enabled ? "#b9c9e4" : "#d6e0ef"
        Behavior on color { ColorAnimation { duration: 110 } }
    }
    contentItem: Text {
        leftPadding: 0; rightPadding: 0
        text: control.displayText; font: control.font
        color: control.enabled ? "#142b4b" : "#62738c"
        verticalAlignment: Text.AlignVCenter; elide: Text.ElideRight
    }
    indicator: Item {
        x: control.width - width - 12; y: (control.height - height) / 2
        width: 12; height: 12
        rotation: control.popup.visible ? 180 : 0
        Behavior on rotation { NumberAnimation { duration: 140; easing.type: Easing.OutCubic } }
        // Chevron from two rounded bars.
        Rectangle { x: 1; y: 5; width: 6.5; height: 1.8; radius: 1; rotation: 40; color: control.enabled ? "#526785" : "#9aa6b8"; antialiasing: true }
        Rectangle { x: 4.5; y: 5; width: 6.5; height: 1.8; radius: 1; rotation: -40; color: control.enabled ? "#526785" : "#9aa6b8"; antialiasing: true }
    }
    delegate: ItemDelegate {
        id: option
        required property int index
        width: ListView.view ? ListView.view.width : control.width
        implicitHeight: 34
        leftPadding: 12; rightPadding: 12
        highlighted: control.highlightedIndex === index
        hoverEnabled: true
        contentItem: Text {
            text: control.textAt(option.index)
            font.family: control.font.family; font.pixelSize: control.font.pixelSize
            font.bold: control.currentIndex === option.index
            color: control.currentIndex === option.index ? "#1f50cc" : "#142b4b"
            verticalAlignment: Text.AlignVCenter; elide: Text.ElideRight
        }
        background: Rectangle {
            x: 4; width: parent.width - 8; radius: 7
            color: option.highlighted ? "#e7effc" : "transparent"
        }
    }
    popup: Popup {
        y: control.height + 4
        width: control.width
        implicitHeight: Math.min(contentItem.implicitHeight + 8, 300)
        padding: 4
        contentItem: ListView {
            clip: true
            implicitHeight: contentHeight
            model: control.popup.visible ? control.delegateModel : null
            currentIndex: control.highlightedIndex
            ScrollIndicator.vertical: ScrollIndicator {}
        }
        background: Rectangle {
            radius: 10; color: "white"; border.color: "#d6e0ef"
            Rectangle { z: -1; x: 0; y: 3; width: parent.width; height: parent.height; radius: parent.radius; color: "#14142b4b" }
        }
    }
}
