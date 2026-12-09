import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Dialogs
import QtQuick.Layouts

Popup {
    id: root
    objectName: "clientOnboarding"
    parent: Overlay.overlay
    anchors.centerIn: parent
    width: Math.min(560, parent.width - 32)
    height: Math.min(content.implicitHeight + 48, parent.height - 32)
    padding: 24
    modal: false
    focus: false
    visible: onboardingService.active
    closePolicy: Popup.NoAutoClose
    background: Rectangle { radius: 12; color: "white"; border.color: "#cad8ee" }
    function record(target) {
        if (settingsService.beginShortcutCapture(target)) recorder.forceActiveFocus()
    }
    function stepTitle() {
        var prefix = onboardingService.step + " / " + onboardingService.stepCount + "  "
        if (onboardingService.stepKind === "structure") return prefix + "导入基础结构包（必需）"
        if (onboardingService.stepKind === "route") return prefix + "导入路线包或前往路线广场"
        if (onboardingService.stepKind === "hotkey") return prefix + "游戏地图键"
        return prefix + "试用游戏控件"
    }
    function stepDescription() {
        if (onboardingService.stepKind === "structure")
            return "星图需要先导入基础结构包才能识别地图与楼层。导入后会自动启用默认渲染底图。"
        if (onboardingService.stepKind === "route")
            return "您可以导入本地路线包，或直接前往“路线广场”挑选热门路线。未导入路线包时将默认使用渲染底图。"
        if (onboardingService.stepKind === "hotkey")
            return "点“修改”，按下和游戏开图相同的键，再点“保存并生效”。不改键可以直接下一步。"
        return "按上面的控件键，或点“点击显示控件”“点击隐藏控件”，把控件显示一次再隐藏一次。"
    }
    function advanceText() {
        if (settingsService.busy) return "正在保存…"
        if (onboardingService.resourceBusy) return "正在导入…"
        if (onboardingService.stepKind === "hotkey") return "下一步：试用控件"
        if (onboardingService.stepKind === "controls") return onboardingService.isLastStep ? "完成，进入页面" : "下一步"
        if (onboardingService.stepKind === "structure") return onboardingService.isLastStep ? "完成，进入页面" : "下一步"
        if (onboardingService.stepKind === "route") return onboardingService.hasRoutePackage ? "完成，进入页面" : "检查路线包"
        return "完成，进入页面"
    }
    FileDialog {
        id: structureDialog
        title: "选择基础结构包"
        fileMode: FileDialog.OpenFiles
        nameFilters: ["星图资源包 (*.xingtu-map *.xingtu-base *.xingtu-route *.zip)", "全部文件 (*)"]
        onAccepted: onboardingService.importPackages(selectedFiles)
    }
    FileDialog {
        id: routeDialog
        title: "选择路线包"
        fileMode: FileDialog.OpenFiles
        nameFilters: ["星图资源包 (*.xingtu-route *.xingtu-map *.xingtu-base *.zip)", "全部文件 (*)"]
        onAccepted: onboardingService.importPackages(selectedFiles)
    }
    component Note: Label {
        Layout.fillWidth: true; wrapMode: Text.WordWrap
        color: "#526785"; font.pixelSize: 13
    }
    contentItem: ScrollView {
        clip: true; contentWidth: availableWidth
        ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
        ColumnLayout {
            id: content
            width: parent.width; spacing: 16
            Label { text: onboardingService.stepKind === "structure" || onboardingService.stepKind === "route" ? "首次使用引导" : "准备快捷键"; color: "#142b4b"; font.pixelSize: 22; font.bold: true }
            Note { text: onboardingService.stepKind === "structure" || onboardingService.stepKind === "route" ? "按顺序完成资源导入与快捷键核对，马上就能开始跑图。完整图解在帮助页的“使用教程”。" : "先核对地图键是否和游戏里打开地图的键一样，再把游戏控件显示、隐藏各一次。完整图解在帮助页的“使用教程”。" }
            Label { text: root.stepTitle(); color: "#183a73"; font.pixelSize: 16; font.bold: true }
            Note { text: root.stepDescription() }
            AppButton {
                visible: onboardingService.canCancelImport && (onboardingService.stepKind === "structure" || onboardingService.stepKind === "route")
                text: "取消操作"
                onClicked: onboardingService.cancelImport()
            }
            ColumnLayout {
                visible: onboardingService.stepKind === "structure"
                Layout.fillWidth: true; spacing: 10
                Note {
                    text: onboardingService.hasStructurePackage ? "✓ 已检测到基础结构包，已默认开启渲染底图。" : "当前尚未检测到基础结构包，请先导入结构包文件。"
                    color: onboardingService.hasStructurePackage ? "#1a7f4b" : "#183a73"
                }
                RowLayout {
                    spacing: 10
                    AppButton {
                        objectName: "onboardingImportStructure"
                        primary: !onboardingService.hasStructurePackage
                        text: onboardingService.resourceBusy ? "正在导入…" : "导入结构包…"
                        enabled: !onboardingService.resourceBusy
                        onClicked: structureDialog.open()
                    }
                }
                Note { visible: onboardingService.resourceMessage.length > 0; text: onboardingService.resourceMessage }
            }
            ColumnLayout {
                visible: onboardingService.stepKind === "route"
                Layout.fillWidth: true; spacing: 10
                Note {
                    text: onboardingService.hasRoutePackage ? "✓ 已检测到路线包，可以继续下一步。" : "当前尚未导入路线包。点击“前往路线广场”可直接下载现成路线。"
                    color: onboardingService.hasRoutePackage ? "#1a7f4b" : "#183a73"
                }
                Flow {
                    Layout.fillWidth: true; spacing: 8
                    AppButton {
                        objectName: "onboardingOpenPlaza"
                        primary: !onboardingService.hasRoutePackage
                        text: "前往路线广场"
                        enabled: !onboardingService.resourceBusy
                        onClicked: onboardingService.openRoutePlaza()
                    }
                    AppButton {
                        objectName: "onboardingImportRoute"
                        text: onboardingService.resourceBusy ? "正在导入…" : "导入本地路线包…"
                        enabled: !onboardingService.resourceBusy
                        onClicked: routeDialog.open()
                    }
                    AppButton {
                        objectName: "onboardingSkipRoute"
                        visible: !onboardingService.hasRoutePackage
                        text: "暂不导入，继续"
                        enabled: !onboardingService.resourceBusy
                        onClicked: onboardingService.skipRouteStep()
                    }
                }
                Note { visible: onboardingService.resourceMessage.length > 0; text: onboardingService.resourceMessage }
            }
            RowLayout {
                visible: onboardingService.stepKind === "hotkey" || onboardingService.stepKind === "controls"
                Layout.fillWidth: true
                Label { Layout.fillWidth: true; text: onboardingService.stepKind === "hotkey" ? (settingsService.persistedValues.hotkey || "未绑定") : (settingsService.persistedValues.actionHotkeys[0] || "未绑定"); font.pixelSize: 20; color: "#183a73" }
                AppButton { objectName: "onboardingRecord"; text: "修改"; enabled: !settingsService.busy; onClicked: root.record(onboardingService.stepKind === "hotkey" ? "hotkey" : "toggle-panel") }
            }
            ColumnLayout {
                visible: (onboardingService.stepKind === "hotkey" || onboardingService.stepKind === "controls") && settingsService.shortcutRecording
                Layout.fillWidth: true; spacing: 10
                FocusScope {
                    id: recorder
                    objectName: "onboardingRecorder"
                    Layout.fillWidth: true; implicitHeight: 52
                    Keys.priority: Keys.BeforeItem
                    Keys.onPressed: function(event) {
                        if (!event.isAutoRepeat) settingsService.captureShortcutKey(event.key, event.modifiers, event.text, false)
                        event.accepted = true
                    }
                    Keys.onReleased: function(event) {
                        if (!event.isAutoRepeat) settingsService.captureShortcutKey(event.key, event.modifiers, event.text, true)
                        event.accepted = true
                    }
                    Rectangle { anchors.fill: parent; radius: 8; color: "#f1f5fc"; border.color: recorder.activeFocus ? "#2f66eb" : "#cad8ee"; border.width: recorder.activeFocus ? 2 : 1 }
                    Label { anchors.centerIn: parent; text: settingsService.shortcutCandidateReady ? settingsService.shortcutCandidate : "在此按键，或使用右键 / 中键 / 侧键"; color: "#183a73" }
                    MouseArea {
                        anchors.fill: parent
                        acceptedButtons: Qt.LeftButton | Qt.RightButton | Qt.MiddleButton | Qt.BackButton | Qt.ForwardButton
                        onPressed: function(mouse) {
                            if (mouse.button === Qt.LeftButton) recorder.forceActiveFocus()
                            else settingsService.captureShortcutMouse(mouse.button, mouse.modifiers)
                        }
                    }
                }
                Note { text: settingsService.shortcutMessage }
                RowLayout {
                    AppButton { objectName: "onboardingCaptureConfirm"; text: settingsService.busy ? "正在保存…" : "保存并生效"; enabled: settingsService.shortcutCandidateReady && !settingsService.busy; onClicked: settingsService.confirmShortcutCapture() }
                    AppButton { objectName: "onboardingCaptureCancel"; enabled: !settingsService.busy; text: "取消修改"; onClicked: settingsService.cancelShortcutCapture() }
                }
            }
            ColumnLayout {
                visible: onboardingService.stepKind === "controls"; Layout.fillWidth: true; spacing: 10
                Note { text: onboardingService.trial.panelVisible ? "控件已显示" : "控件已隐藏" }
                Note { text: "显示一次：" + (onboardingService.trial.shown ? "已完成" : "未完成") }
                Note { text: "隐藏一次：" + (onboardingService.trial.hidden ? "已完成" : "未完成") }
                RowLayout {
                    AppButton { text: "点击显示控件"; enabled: onboardingService.trial.canShow; onClicked: onboardingService.tryControls(true) }
                    AppButton { text: "点击隐藏控件"; enabled: onboardingService.trial.canHide; onClicked: onboardingService.tryControls(false) }
                }
            }
            Note { visible: text.length > 0; text: onboardingService.message; color: "#b8364a" }
            Flow {
                Layout.fillWidth: true; spacing: 8
                AppButton { visible: onboardingService.canDismiss; text: "以后再说"; onClicked: onboardingService.dismiss() }
                AppButton { visible: onboardingService.step > 1; text: "上一步"; enabled: !settingsService.busy && !onboardingService.resourceBusy; onClicked: onboardingService.back() }
                AppButton {
                    objectName: "onboardingAdvance"
                    primary: onboardingService.stepKind !== "route" || onboardingService.hasRoutePackage
                    text: root.advanceText()
                    enabled: !settingsService.busy && !onboardingService.resourceBusy && (onboardingService.stepKind !== "structure" || onboardingService.hasStructurePackage)
                    onClicked: onboardingService.advance()
                }
            }
        }
    }
}
