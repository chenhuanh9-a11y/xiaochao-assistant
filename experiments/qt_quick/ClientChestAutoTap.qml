import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

ColumnLayout {
    id: root
    property var service: typeof chestAutoTapService !== "undefined" ? chestAutoTapService : null
    property var state: service ? service.snapshot : ({})
    property bool helpExpanded: false
    property string capturingTarget: ""
    spacing: 10
    enabled: !!service

    function apply(enabled) {
        if (service) service.update(enabled, root.state.holdKey || "F8", root.state.tapKey || "F", interval.text)
    }
    function startCapture(target) {
        if (!service) return
        root.capturingTarget = target
        service.setCapturing(true)
        if (target === "hold") holdCapture.forceActiveFocus()
        else if (target === "tap") tapCapture.forceActiveFocus()
    }
    function stopCapture() {
        if (root.capturingTarget !== "") {
            root.capturingTarget = ""
            if (service) service.setCapturing(false)
        }
    }
    onVisibleChanged: if (!visible) stopCapture()

    component KeyCaptureBox: FocusScope {
        id: box
        required property string target
        required property string keyText
        property string idleHint: "点击后按键"
        readonly property bool recording: root.capturingTarget === target
        Layout.fillWidth: true
        implicitHeight: 38
        activeFocusOnTab: true
        Keys.priority: Keys.BeforeItem
        onActiveFocusChanged: {
            if (!activeFocus && recording) root.stopCapture()
        }
        Keys.onPressed: function(event) {
            if (!recording || event.isAutoRepeat) return
            event.accepted = true
            if (event.key === Qt.Key_Escape) {
                root.stopCapture()
                return
            }
            if (event.key === Qt.Key_Control || event.key === Qt.Key_Shift
                    || event.key === Qt.Key_Alt || event.key === Qt.Key_Meta) {
                return
            }
            if (root.service) {
                var res = root.service.captureKey(box.target, event.key, event.text)
                if (res && res.success) root.stopCapture()
            }
        }
        Rectangle {
            anchors.fill: parent
            radius: 8
            color: box.recording ? "#eef4ff" : "white"
            border.color: box.recording ? "#2f66eb" : (boxArea.containsMouse ? "#9db6dc" : "#d6e0ef")
            border.width: box.recording ? 2 : 1
            Label {
                anchors.centerIn: parent
                width: parent.width - 16
                horizontalAlignment: Text.AlignHCenter
                elide: Text.ElideRight
                font.family: "Microsoft YaHei UI"
                font.pixelSize: 13
                font.bold: !box.recording
                color: box.recording ? "#235ce9" : "#183a73"
                text: box.recording ? "请按键…（Esc取消）" : (box.keyText || box.idleHint)
            }
            MouseArea {
                id: boxArea
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                acceptedButtons: Qt.LeftButton | Qt.BackButton | Qt.ForwardButton
                onPressed: function(mouse) {
                    if (mouse.button === Qt.LeftButton) {
                        if (box.recording) root.stopCapture()
                        else root.startCapture(box.target)
                        return
                    }
                    if (box.recording && root.service) {
                        var res = root.service.captureMouse(box.target, mouse.button)
                        if (res && res.success) root.stopCapture()
                    }
                }
            }
        }
    }

    Label { text: "开箱连点"; font.pixelSize: 18; font.bold: true; color: "#142b4b" }
    Label { text: "按住触发键连点，松开停止。点击按键框直接按键盘录入。"; font.pixelSize: 14; color: "#526785"; wrapMode: Text.WordWrap; Layout.fillWidth: true }
    AppSwitch { objectName: "chestAutoTapEnabled"; text: "开启开箱连点"; checked: root.state.savedEnabled || false; onClicked: root.apply(checked) }
    Label { visible: !!root.state.waitingForRound; objectName: "chestRoundPause"; text: "下一局自动恢复"; font.pixelSize: 14; color: "#526785"; wrapMode: Text.WordWrap; Layout.fillWidth: true }
    RowLayout {
        visible: !!root.state.needsManualResume
        Label { text: "已暂停"; font.pixelSize: 14; color: "#b8364a"; wrapMode: Text.WordWrap; Layout.fillWidth: true }
        AppButton { objectName: "chestResume"; text: "重新就绪"; onClicked: root.apply(true) }
    }
    GridLayout {
        columns: width < 420 ? 1 : 3; Layout.fillWidth: true; columnSpacing: 12
        ColumnLayout {
            Layout.fillWidth: true
            Label { text: "按住触发"; color: "#526785" }
            KeyCaptureBox {
                id: holdCapture
                objectName: "chestHoldKey"
                target: "hold"
                keyText: root.state.holdKey || "F8"
                Accessible.name: "按住触发按键"
            }
        }
        ColumnLayout {
            Layout.fillWidth: true
            Label { text: "连发按键"; color: "#526785" }
            KeyCaptureBox {
                id: tapCapture
                objectName: "chestTapKey"
                target: "tap"
                keyText: root.state.tapKey || "F"
                Accessible.name: "连发按键"
            }
        }
        ColumnLayout {
            Layout.fillWidth: true
            Label { text: "间隔（毫秒）"; color: "#526785" }
            TextField {
                id: interval
                objectName: "chestInterval"
                Layout.fillWidth: true
                implicitHeight: 38
                text: String(root.state.intervalMs || 90)
                validator: IntValidator { bottom: 20; top: 500 }
                onEditingFinished: root.apply(root.state.savedEnabled || false)
            }
        }
    }
    Label { objectName: "chestOperationMessage"; visible: (!root.state.waitingForRound || !!root.state.error) && !root.state.running; text: root.state.message || "请先连接游戏并启用快捷键"; font.pixelSize: 14; color: root.state.error ? "#b8364a" : "#526785"; wrapMode: Text.WordWrap; Layout.fillWidth: true }
    Label { visible: !!root.state.running; text: root.state.status || ""; font.pixelSize: 14; color: "#17775a"; wrapMode: Text.WordWrap; Layout.fillWidth: true }
    AppButton { objectName: "chestHelpToggle"; text: root.helpExpanded ? "收起说明" : "使用说明"; selected: root.helpExpanded; onClicked: root.helpExpanded = !root.helpExpanded }
    Label {
        objectName: "chestHelpText"; visible: root.helpExpanded
        text: "开启后跨局保留，游戏关闭重开后也会自动恢复。重新回到游戏时先松开触发键，再按住才会连发。\n点击“按住触发”或“连发按键”框后直接按键盘录入（触发键还支持 F1–F12 和鼠标侧键），按 Esc 取消。\n切出游戏、输入文字或录入快捷键时自动暂停；快捷键冲突或按键故障时，处理提示后点击“重新就绪”。"
        font.pixelSize: 14; color: "#526785"; wrapMode: Text.WordWrap; Layout.fillWidth: true
    }
}
