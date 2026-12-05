import QtQuick
import QtQuick.Controls.Basic

// Shared progress bar: rounded track, brand-blue fill. Indeterminate shows a
// sliding segment that animates only while the bar is actually visible.
ProgressBar {
    id: control
    implicitHeight: 8
    background: Rectangle {
        implicitWidth: 200; implicitHeight: 8
        radius: 4; color: "#dfe7f4"
    }
    contentItem: Item {
        implicitWidth: 200; implicitHeight: 8
        clip: true
        Rectangle {
            visible: !control.indeterminate
            width: control.visualPosition * parent.width; height: parent.height
            radius: 4; color: control.enabled ? "#2f66eb" : "#b7c1d3"
        }
        Rectangle {
            id: runner
            visible: control.indeterminate
            width: Math.max(40, parent.width * .3); height: parent.height
            radius: 4; color: "#2f66eb"
            XAnimator on x {
                running: control.indeterminate && control.visible && runner.visible
                from: -runner.width; to: runner.parent.width
                duration: 1100; loops: Animation.Infinite; easing.type: Easing.InOutQuad
            }
        }
    }
}
