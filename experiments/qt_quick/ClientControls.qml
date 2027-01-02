pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Window {
    id: panel
    palette: ClientPalette {}
    objectName: "clientControlsWindow"
    title: "星图 · 游戏控制"
    visible: false
    width: effectiveCollapsed ? 64 : 352
    height: effectiveCollapsed ? 64 : Math.min(expandedHeightLimit, Math.max(243, naturalExpandedHeight))
    property var snapController: null
    color: "transparent"
    flags: Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus
    property bool collapsed: false
    property int expandedHeightLimit: 640
    readonly property bool editing: clientCoordinator.referenceEditing === true
    readonly property bool effectiveCollapsed: collapsed && !editing
    readonly property real naturalExpandedHeight: header.height + 24 + scrollContent.implicitHeight + (editing ? 76 : 0)
    readonly property var preferences: settingsService.values
    readonly property var committedShortcuts: settingsService.persistedValues.actionHotkeys || []
    readonly property var layout: preferences.gameControlLayout || ({order: [], enabled: [], display: {}})
    readonly property var snapshot: session.snapshot
    property var groupChoices: []
    property string groupChoicesKey: ""
    readonly property bool streamingSeason: snapshot.usesCandidatePoolLock === true || snapshot.season !== "s0"
    readonly property bool groupVisible: snapshot.supportsSimilarGroups !== false && !streamingSeason && !!snapshot.groupId && groupChoices.length > 1
        && (snapshot.identityPhase === "GROUP_LOCKED" || snapshot.identityPhase === "MEMBER_VERIFIED"
            || snapshot.identityPhase === "MANUAL_MEMBER_CONFIRMED")
        && snapshot.candidateEditMode !== true
    readonly property string groupMember: snapshot.currentGroupMemberId || snapshot.provisionalMapId
        || snapshot.durableMapId || snapshot.mapId || ""
    readonly property string groupDesired: snapshot.desiredGroupMemberId || ""
    readonly property string groupChoice: groupDesired || groupMember
    readonly property string groupChoiceStatus: snapshot.groupMemberChoiceStatus || ""
    readonly property bool groupAwaiting: groupChoiceStatus === "awaiting-geometry" || groupChoiceStatus === "awaiting-material"
    readonly property bool groupHeld: snapshot.manualGroupMemberHeld === true
    readonly property bool groupPending: snapshot.groupMemberSelectionPending === true
    readonly property string appliedMode: session.appliedMode || session.currentMode
    readonly property bool compactAutomatic: false
    property bool recoveryExpanded: false
    property bool mapSelectionRequested: false
    onVisibleChanged: { if (!visible) mapSelectionRequested = false }
    readonly property var activeModules: {
        const ordered = layout.order.slice()
        if (mapSelectionRequested && !streamingSeason) {
            for (const key of ["manual_map", "recognition"])
                if (ordered.indexOf(key) < 0) ordered.push(key)
        }
        return ordered.filter(function(key) {
            return (layout.enabled.indexOf(key) >= 0
                    || (mapSelectionRequested && (key === "manual_map" || key === "recognition")))
                && (!streamingSeason || (key !== "manual_map" && key !== "recognition"))
        })
    }
    readonly property var privateIdentity: snapshot.privateExperiment || ({})
    readonly property string privateLockedMap: privateIdentity.privateLockMapId || ""
    readonly property bool privateIdentityRetained: streamingSeason && snapshot.roundActive === true
        && privateIdentity.privateExperimentalLocked === true && privateLockedMap.length > 0
    readonly property bool privatePoseCurrent: snapshot.displayAuthorized === true
        && (snapshot.provisionalMapId || snapshot.mapId || "") === privateLockedMap
    readonly property bool unconfirmedCandidate: snapshot.identityLocked !== true
        && (snapshot.candidateDisplayOnly === true || snapshot.identityPhase === "CANDIDATE_DISPLAY")
    readonly property var actionOrder: ["toggle-panel", "candidate-prev", "candidate-next", "confirm-round", "cycle-floor", "end-round", "toggle-sheet-visibility", "start-round", "toggle-round", "manual-map-picker"]
    readonly property bool manualSelection: preferences.mapSelectionMode === "manual"
    Component.onCompleted: syncGroupChoices()
    onSnapshotChanged: syncGroupChoices()
    function syncGroupChoices() {
        const ids = snapshot.groupMemberIds || []
        const named = snapshot.groupMemberRows || []
        const candidates = snapshot.candidateRows || []
        const rows = []
        for (let i = 0; i < ids.length; ++i) {
            const id = String(ids[i])
            if (!id || rows.some(row => row.mapId === id)) continue
            const name = named.find(row => row.mapId === id) || candidates.find(row => row.mapId === id)
            rows.push({mapId: id, name: name && name.name ? name.name : id})
        }
        const key = JSON.stringify(rows)
        if (key !== groupChoicesKey) { groupChoicesKey = key; groupChoices = rows }
    }
    function chooseCandidate(index, row) {
        let payload = {index: index}
        if (row && row.selectionSeason && row.selectionSeason !== "s0")
            payload.candidateMapId = row.mapId
        if (row && row.structureSupported === true) {
            payload.mapId = row.mapId
            payload.structureFrameId = row.structureFrameId
            payload.structureGeneration = row.structureGeneration
            payload.structureRoundId = row.structureRoundId
        }
        session.dispatchWithPayload("select_candidate", payload)
    }
    function groupName(id) {
        const row = groupChoices.find(row => row.mapId === id)
        return row ? row.name : (id || "待核对")
    }
    function groupSelectionText() {
        if (groupDesired && groupAwaiting)
            return "已选" + groupName(groupDesired) + (groupChoiceStatus === "awaiting-material" ? "，正在切换；当前地图" : "，等待定位；当前地图") + groupName(groupMember)
        if (groupDesired || groupHeld) return "本局已选：" + groupName(groupChoice)
        return (snapshot.identityPhase === "MEMBER_VERIFIED" ? "当前地图：" : "当前暂用：") + groupName(groupMember) + " · 请选择本局地图"
    }
    function groupReason() {
        if (snapshot.contextPending || snapshot.roundPreparing) return "正在切换环境，请稍后选择"
        if (snapshot.resourceLocked) return "正在更新资源，请稍后选择"
        if (groupPending) return "正在核对所选地图，当前显示暂不改变"
        if (session.busy && snapshot.pendingAction !== "refresh_map") return "当前操作尚未完成，请稍后选择"
        if (!snapshot.roundActive) return "请先开始本局识别"
        if (!snapshot.commands || !snapshot.commands.select_group_member || !snapshot.commands.select_group_member.available)
            return snapshot.groupMemberSelectionReason || "请打开游戏地图后再选择"
        return ""
    }
    function groupPayload(id) {
        return {mapId: id, groupId: snapshot.groupId, groupGeneration: snapshot.groupGeneration,
            cycleId: snapshot.cycleId, floor: String(snapshot.floor || "")}
    }
    readonly property bool backgroundPolling: snapshot.pendingAction === "observe_candidate_floor"
        || snapshot.pendingAction === "observe_manual_floor"
    function available(action) {
        return !!snapshot.commands && !!snapshot.commands[action] && snapshot.commands[action].available
               && !snapshot.resourceLocked && (!session.busy || backgroundPolling || action === "end_round")
    }
    function modeAvailable() {
        return !!snapshot.commands && !!snapshot.commands.set_game_mode && snapshot.commands.set_game_mode.available
               && !snapshot.roundActive && !snapshot.roundPreparing && !snapshot.resourceLocked
               && !snapshot.contextPending && !settingsService.busy
               && (!session.busy || snapshot.pendingAction === "refresh_map")
    }
    function provisionalGroup() {
        return snapshot.identityPhase === "GROUP_LOCKED" || (snapshot.groupLocked
            && snapshot.identityPhase !== "MEMBER_VERIFIED" && snapshot.identityPhase !== "MANUAL_MEMBER_CONFIRMED")
    }
    function mapText() {
        if (privateIdentityRetained) return "本局 " + (snapshot.mapId === privateLockedMap && snapshot.mapName ? snapshot.mapName : privateLockedMap)
        if (unconfirmedCandidate)
            return "候选 " + (snapshot.provisionalMapName || snapshot.provisionalMapId || snapshot.mapName || snapshot.mapId || "待核对")
        if (snapshot.identityPhase === "MANUAL_MEMBER_CONFIRMED") {
            var id = snapshot.currentGroupMemberId || snapshot.manualGroupMemberId || snapshot.mapId || ""
            var rows = snapshot.groupMemberRows || []
            var row = rows.find(function(value) { return value.mapId === id })
            return row && row.name ? row.name : snapshot.mapName || id
        }
        if (provisionalGroup()) return snapshot.provisionalMapId ? "暂用 " + snapshot.provisionalMapId : "相似组 " + (snapshot.groupId || "")
        return snapshot.mapName || snapshot.mapId || ""
    }
    function statusText() {
        if (snapshot.contextPending) return "正在切换模式或路线"
        if (snapshot.s1FormalRoundLock === true && snapshot.identityLocked === true)
            return "地图已锁定 · " + (snapshot.displayAuthorized ? outputStatus() : "位置待核对")
        if (snapshot.s1FormalRoundLock === true && snapshot.roundActive && snapshot.s1RemainingCandidateCount > 0)
            return "正在核对 · 剩余 " + snapshot.s1RemainingCandidateCount + " 个候选"
        if (privateIdentityRetained) return "实验锁定 · " + (privatePoseCurrent ? outputStatus() : "位置待核对")
        if (unconfirmedCandidate) return (snapshot.evidenceKind === "recorded" ? "录制研究" : "自动候选")
            + " · 地图未确认 · " + (snapshot.displayAuthorized ? outputStatus() : "位置待核对")
        if (snapshot.manualSelectionPending) return "手动选图 · 等待选择本局地图"
        if (session.busy && snapshot.pendingAction === "start_round") return "正在准备本局"
        if (snapshot.roundPreparing) return "已准备 · 打开游戏地图后开始"
        if (groupDesired && groupAwaiting) return groupChoiceStatus === "awaiting-material" ? "已选地图 · 等待素材" : "已选地图 · 等待定位"
        if (snapshot.identityPhase === "MANUAL_MEMBER_CONFIRMED") return "本局已手动选择 · " + (snapshot.displayAuthorized ? outputStatus() : "位置待核对")
        if (provisionalGroup()) return snapshot.displayAuthorized ? "相似组已锁定 · " + outputStatus() : "相似组已锁定 · 位置待核对"
        if (snapshot.identityPhase === "MEMBER_VERIFIED") return snapshot.displayAuthorized ? "地图已核对 · " + outputStatus() : "地图已核对 · 位置待核对"
        if (!clientCoordinator.boundWindow) {
            return snapshot.roundActive || snapshot.mapOpen || snapshot.mapId || snapshot.observedFloor ? "游戏连接待核对" : "等待游戏"
        }
        if (!snapshot.roundActive) return "游戏已连接 · 等待开始本局"
        if (snapshot.mapOpen) return snapshot.displayAuthorized ? "地图已打开 · " + outputStatus() : "地图已打开 · 正在核对"
        return "本局进行中"
    }
    function outputStatus() {
        return preferences.sheetVisibilityEnabled === false ? "贴合已隐藏" + (shortcut("toggle-sheet-visibility") ? " · " + shortcut("toggle-sheet-visibility") + "显示" : "") : "贴合已就绪"
    }
    function shortcut(action) {
        var index = actionOrder.indexOf(action)
        return index >= 0 ? committedShortcuts[index] || "" : ""
    }
    function commit(key) { settingsService.saveFields([key]) }
    function savePosition() {
        settingsService.setValue("compactPosition", [Math.round(x), Math.round(y)])
        commit("compactPosition")
    }
    function floorDisplayLabel(raw) {
        var text = String(raw || "")
        if (!text) return ""
        if (/^-[1-9][0-9]*$/.test(text)) return "B" + Math.abs(Number(text))
        if (/^[BF]/i.test(text)) return text.toUpperCase()
        if (/^[1-9][0-9]*$/.test(text)) return "F" + text
        return text
    }
    function floorText() {
        if (snapshot.controlFloorText) return snapshot.controlFloorText
        var label = floorDisplayLabel(snapshot.observedFloor)
        return label ? "观测楼层 " + label : "楼层待核对"
    }
    function visibilityText(value, yes, no, unknown) { return value === true ? yes : value === false ? no : unknown }

    component ControlButton: AppButton {
        property string hint: ""
        implicitHeight: 34; font.pixelSize: 13; font.bold: true; padding: 6
        ToolTip.visible: hovered && hint.length > 0
        ToolTip.text: hint
        ToolTip.delay: 450
    }
    component AssistedButton: ControlButton {
        required property string command
        required property string candidateId
        property var heldChoice: null
        // The list can change while the mouse is down. Confirm the ID shown
        // on press and let the runtime check the same pool and revision.
        onPressed: heldChoice = {mapId: candidateId, candidatePool: panel.snapshot.s1AssistedPool}
        onCanceled: heldChoice = null
        onClicked: {
            const choice = heldChoice
            heldChoice = null
            if (choice && choice.mapId && choice.mapId === candidateId
                    && choice.candidatePool === panel.snapshot.s1AssistedPool)
                session.dispatchWithPayload(command, choice)
        }
    }
    component KeyHint: Label {
        color: "#5c677d"; font.family: "Microsoft YaHei UI"; font.pixelSize: 11
        wrapMode: Text.Wrap; horizontalAlignment: Text.AlignHCenter
        visible: text.length > 0; Layout.fillWidth: true
    }
    component PanelDrag: MouseArea {
        property bool expandOnClick: false
        property point previousPoint
        property point pressPoint
        property real travel: 0
        property bool dragging: false
        onPressed: function(mouse) {
            previousPoint = mapToGlobal(mouse.x, mouse.y)
            pressPoint = previousPoint; travel = 0; dragging = false
        }
        onPositionChanged: function(mouse) {
            if (!pressed) return
            var point = mapToGlobal(mouse.x, mouse.y)
            travel = Math.max(travel, Math.abs(point.x - pressPoint.x), Math.abs(point.y - pressPoint.y))
            if (travel > 3 && !dragging) { dragging = true; if (panel.snapController) panel.snapController.beginDrag() }
            panel.x += point.x - previousPoint.x; panel.y += point.y - previousPoint.y
            previousPoint = point
        }
        onReleased: {
            if (expandOnClick && travel <= 3) windows.toggleCollapsed("controls")
            else if (travel > 3) { if (panel.snapController) panel.snapController.releaseDrag(); panel.savePosition() }
        }
    }
    component OpacityControl: ColumnLayout {
        id: cell
        required property string settingKey
        required property string title
        property bool edited: false
        Layout.fillWidth: true; spacing: 0
        RowLayout {
            Layout.fillWidth: true
            Label { text: cell.title; color: "#5c677d"; font.family: "Microsoft YaHei UI"; font.pixelSize: 12; Layout.fillWidth: true }
            Label { text: Math.round(panel.preferences[cell.settingKey] * 100) + "%"; color: "#142035"; font.family: "Microsoft YaHei UI"; font.bold: true; font.pixelSize: 12 }
        }
        AppSlider {
            Layout.fillWidth: true; implicitHeight: 32
            from: 0; to: 100; stepSize: 1
            value: Math.round(panel.preferences[cell.settingKey] * 100)
            Accessible.name: cell.title
            onMoved: { cell.edited = true; settingsService.setValue(cell.settingKey, value / 100) }
            onPressedChanged: if (!pressed && cell.edited) { panel.commit(cell.settingKey); cell.edited = false }
            Keys.onReleased: if (cell.edited) { panel.commit(cell.settingKey); cell.edited = false }
        }
    }

    Rectangle {
        objectName: "controlExpandedSurface"
        anchors.fill: parent; visible: !panel.effectiveCollapsed
        radius: 12; color: Qt.rgba(1, 1, 1, panel.preferences.interfaceOpacity)
        Item {
            id: header
            anchors.top: parent.top; anchors.topMargin: 8
            anchors.left: parent.left; anchors.right: parent.right; anchors.leftMargin: 12; anchors.rightMargin: 12
            height: 76
            ColumnLayout {
                anchors.left: parent.left; anchors.right: tools.left; anchors.rightMargin: 8; anchors.top: parent.top
                spacing: 3
                Label { objectName: "controlStatusText"; text: panel.statusText(); color: "#5c677d"; font.family: "Microsoft YaHei UI"; font.pixelSize: 13; font.bold: true; Layout.fillWidth: true; elide: Text.ElideRight }
                Label { objectName: "controlMapFloorText"; text: panel.mapText() + (panel.mapText() ? " · " : "") + panel.floorText(); color: "#5c677d"; font.family: "Microsoft YaHei UI"; font.pixelSize: 12; Layout.fillWidth: true; elide: Text.ElideRight }
            }
            Label {
                anchors.left: parent.left; anchors.right: parent.right; anchors.bottom: parent.bottom; anchors.bottomMargin: 8
                text: (panel.preferences.sheetVisibilityEnabled === false ? "贴合已隐藏" + (panel.shortcut("toggle-sheet-visibility") ? "/" + panel.shortcut("toggle-sheet-visibility") : "") : panel.visibilityText(panel.snapshot.overlayVisible, "贴合已显示", "贴合暂不可见", "贴合状态待核对")) + " · " + panel.visibilityText(panel.snapshot.referenceVisible, "定点已显示", "定点暂不可见", "定点状态待核对")
                color: "#5c677d"; font.family: "Microsoft YaHei UI"; font.pixelSize: 11; elide: Text.ElideRight
            }
            PanelDrag { anchors.fill: parent; anchors.rightMargin: 88 }
            Row {
                id: tools
                anchors.top: parent.top; anchors.right: parent.right; spacing: 4
                ControlButton { objectName: "controlCollapseButton"; text: "收起"; implicitWidth: 40; implicitHeight: 30; enabled: !panel.editing; onClicked: windows.toggleCollapsed("controls") }
                ControlButton {
                    id: moreButton
                    objectName: "controlMoreButton"
                    implicitWidth: 28; implicitHeight: 30
                    Accessible.name: "更多控制操作"
                    contentItem: Canvas {
                        implicitWidth: 16; implicitHeight: 16
                        onPaint: {
                            var context = getContext("2d"); context.clearRect(0, 0, width, height); context.fillStyle = "#1f50cc"
                            for (var i = 0; i < 3; ++i) { context.beginPath(); context.arc(width / 2 - 4 + i * 4, height / 2, 1, 0, Math.PI * 2); context.fill() }
                        }
                    }
                    onClicked: moreMenu.open()
                    Menu {
                        id: moreMenu
                        y: moreButton.height
                        MenuItem { text: "主页"; onTriggered: clientCoordinator.navigate("home") }
                        MenuItem { text: "自定义控件"; onTriggered: clientCoordinator.navigate("settings") }
                        MenuItem { objectName: "controlHideControls"; text: "隐藏控件"; onTriggered: clientCoordinator.hideControls() }
                        MenuSeparator {}
                        MenuItem { text: "重新识别"; enabled: panel.available("capture_now"); onTriggered: {
                            if (panel.streamingSeason) session.dispatchWithPayload("capture_now", {forceCatalogue: true})
                            else session.dispatch("capture_now")
                        } }
                    }
                }
            }
        }
        ScrollView {
            id: scroll
            objectName: "controlContentScroll"
            anchors.left: parent.left; anchors.right: parent.right; anchors.top: header.bottom; anchors.bottom: editBar.top
            anchors.leftMargin: 12; anchors.rightMargin: 12; anchors.bottomMargin: 8
            clip: true; contentWidth: availableWidth
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
            ColumnLayout {
                id: scrollContent
                width: scroll.availableWidth; spacing: 4
                ColumnLayout {
                    objectName: "controlGroupMemberSection"
                    visible: panel.groupVisible
                    enabled: panel.groupVisible
                    Layout.fillWidth: true; Layout.bottomMargin: visible ? 8 : 0; spacing: 4
                    Label { text: "选择本组地图"; color: "#142b4b"; font.family: "Microsoft YaHei UI"; font.pixelSize: 13; font.bold: true; Layout.fillWidth: true }
                    Label {
                        objectName: "controlGroupMemberCurrent"
                        text: panel.groupSelectionText()
                        color: "#526785"; font.family: "Microsoft YaHei UI"; font.pixelSize: 12
                        Layout.fillWidth: true; wrapMode: Text.Wrap
                    }
                    Repeater {
                        model: panel.groupChoices
                        delegate: ControlButton {
                            id: memberButton
                            required property var modelData
                            objectName: "controlGroupMember_" + modelData.mapId
                            text: modelData.name + (selected ? (panel.groupDesired || panel.groupHeld ? " · 已选" : panel.snapshot.identityPhase === "MEMBER_VERIFIED" ? " · 当前" : " · 暂用") : "")
                            selected: modelData.mapId === panel.groupChoice
                            enabled: !(selected && (panel.groupDesired || panel.groupHeld)) && panel.groupReason() === ""
                            Layout.fillWidth: true; implicitWidth: 1
                            hint: modelData.name + (panel.groupReason() ? "\n" + panel.groupReason() : "")
                            Accessible.name: text
                            contentItem: Text {
                                text: memberButton.text; font: memberButton.font
                                color: !memberButton.enabled ? "#8491a7" : "#1f50cc"
                                horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
                                elide: Text.ElideRight
                            }
                            onClicked: session.dispatchWithPayload("select_group_member", panel.groupPayload(modelData.mapId))
                        }
                    }
                    Label {
                        objectName: "controlGroupMemberReason"
                        text: panel.groupReason() || (panel.groupAwaiting ? "将自动重试，也可选择本组其他地图。" : panel.snapshot.groupMemberSelectionReason || "选定后，本局保持此地图；切换楼层仍需核对位置。")
                        color: "#526785"; font.family: "Microsoft YaHei UI"; font.pixelSize: 11
                        Layout.fillWidth: true; wrapMode: Text.Wrap
                    }
                }
                ColumnLayout {
                    id: s1AssistedLockSection
                    objectName: "controlS1AssistedLockSection"
                    readonly property var candidates: panel.snapshot.s1AssistedCandidates || []
                    readonly property string previewId: String(panel.snapshot.s1AssistedPreviewMapId || "")
                    readonly property string previewName: {
                        for (var i = 0; i < candidates.length; ++i) {
                            if (String(candidates[i].mapId || "") === previewId)
                                return String(candidates[i].name || candidates[i].mapId || "")
                        }
                        return ""
                    }
                    visible: panel.snapshot.s1FormalRoundLock === true
                             && panel.snapshot.identityLocked !== true
                             && candidates.length >= 2 && candidates.length <= 3
                             && !panel.editing
                    Layout.fillWidth: true; Layout.bottomMargin: visible ? 8 : 0; spacing: 4
                    Label {
                        text: "剩余 " + s1AssistedLockSection.candidates.length + " 个候选 · 点击比对后锁定"
                        color: "#142b4b"; font.family: "Microsoft YaHei UI"; font.pixelSize: 12; font.bold: true
                        Layout.fillWidth: true
                    }
                    RowLayout {
                        Layout.fillWidth: true; spacing: 4
                        Repeater {
                            model: s1AssistedLockSection.candidates
                            delegate: AssistedButton {
                                required property var modelData
                                objectName: "controlS1AssistedCandidate_" + modelData.mapId
                                text: String(modelData.name || modelData.mapId)
                                selected: String(modelData.mapId) === s1AssistedLockSection.previewId
                                enabled: panel.available("preview_s1_candidate")
                                Layout.fillWidth: true; implicitWidth: 1; implicitHeight: 30
                                hint: "切换预览 " + text + "，不会直接锁死"
                                command: "preview_s1_candidate"
                                candidateId: String(modelData.mapId)
                            }
                        }
                    }
                    AssistedButton {
                        objectName: "controlS1AssistedLockButton"
                        text: s1AssistedLockSection.previewName ? ("锁定 " + s1AssistedLockSection.previewName) : "请先选择候选"
                        primary: true; Layout.fillWidth: true; implicitHeight: 32
                        enabled: panel.available("lock_s1_candidate") && s1AssistedLockSection.previewId !== ""
                        hint: "确认当前比对无误后，正式锁定本局地图"
                        command: "lock_s1_candidate"
                        candidateId: s1AssistedLockSection.previewId
                    }
                }
                AssistedButton {
                    objectName: "controlS1AssistedUnlockButton"
                    visible: panel.snapshot.s1ManualRoundLocked === true
                             && !!panel.snapshot.commands && !!panel.snapshot.commands.unlock_s1_candidate
                             && panel.snapshot.commands.unlock_s1_candidate.available && !panel.editing
                    enabled: panel.available("unlock_s1_candidate")
                    text: "锁错了？重新选候选"
                    Layout.fillWidth: true; Layout.bottomMargin: visible ? 6 : 0; implicitHeight: 30
                    hint: "取消刚才的手动锁定，回到剩余候选重新比对"
                    command: "unlock_s1_candidate"
                    candidateId: String(panel.snapshot.durableMapId || "")
                }
                ColumnLayout {
                    id: modules
                    Layout.fillWidth: true; spacing: 4
                    Repeater {
                        model: panel.activeModules
                        delegate: Loader {
                            required property string modelData
                            Layout.fillWidth: true
                            sourceComponent: modelData === "display" ? displayModule : modelData === "mode" ? modeModule : modelData === "manual_map" || modelData === "map" ? manualMapModule : modelData === "recognition" ? recognitionModule : roundModule
                        }
                    }
                }
                ControlButton {
                    objectName: "controlRecoveryToggle"
                    visible: panel.compactAutomatic
                    text: panel.recoveryExpanded ? "收起恢复选项" : "手动恢复 / 更多"
                    Layout.fillWidth: true
                    onClicked: panel.recoveryExpanded = !panel.recoveryExpanded
                }
                Loader {
                    active: panel.compactAutomatic && panel.recoveryExpanded
                    visible: active; Layout.fillWidth: true
                    sourceComponent: manualMapModule
                }
            }
        }
        ColumnLayout {
            id: editBar
            anchors.left: parent.left; anchors.right: parent.right; anchors.bottom: parent.bottom
            anchors.leftMargin: 12; anchors.rightMargin: 12; anchors.bottomMargin: panel.editing ? 8 : 0
            height: panel.editing ? 64 : 0; visible: panel.editing; spacing: 3
            Label { text: "正在调整定点地图位置"; color: "#2f66eb"; font.family: "Microsoft YaHei UI"; font.pixelSize: 12; Layout.fillWidth: true }
            RowLayout {
                Layout.fillWidth: true; spacing: 6
                ControlButton { text: "完成"; Layout.fillWidth: true; onClicked: clientCoordinator.finishReferenceEdit() }
                ControlButton { text: "取消"; Layout.fillWidth: true; onClicked: clientCoordinator.cancelReferenceEdit() }
            }
        }
    }

    Rectangle {
        objectName: "controlCollapsedOrb"
        anchors.fill: parent; visible: panel.effectiveCollapsed
        radius: 32; color: orbDrag.pressed ? "#dce6fc" : "#eaf1ff"
        border.color: "#c0d0e9"; border.width: 1
        Image { width: 30; height: 30; x: 17; y: 8; source: "icons/panel.png"; sourceSize.width: 60; sourceSize.height: 60 }
        Label { anchors.horizontalCenter: parent.horizontalCenter; y: 40; text: "展开"; color: "#2f66eb"; font.family: "Microsoft YaHei UI"; font.pixelSize: 11 }
        PanelDrag { id: orbDrag; anchors.fill: parent; expandOnClick: true; cursorShape: Qt.PointingHandCursor }
    }

    Component {
        id: displayModule
        ColumnLayout {
            spacing: 4
            RowLayout {
                Layout.fillWidth: true; Layout.topMargin: 6; spacing: 6
                ColumnLayout {
                    Layout.fillWidth: true; Layout.preferredWidth: 1; Layout.alignment: Qt.AlignTop; spacing: 2
                    ControlButton { objectName: "controlAlignedVisibility"; text: panel.preferences.sheetVisibilityEnabled ? "隐藏贴合" : "显示贴合"; icon.source: "icons/route.png"; selected: panel.preferences.sheetVisibilityEnabled === true; enabled: !settingsService.busy; Layout.fillWidth: true; hint: "切换贴合图显示，识别与地图状态继续保留"; onClicked: clientCoordinator.toggleAlignedVisibility() }
                    KeyHint { text: panel.shortcut("toggle-sheet-visibility") }
                }
                ColumnLayout {
                    visible: true
                    Layout.fillWidth: true; Layout.preferredWidth: 1; Layout.alignment: Qt.AlignTop; spacing: 2
                    ControlButton { objectName: "controlReferenceVisibility"; text: panel.preferences.referenceSheetVisible ? "隐藏定点" : "显示定点"; icon.source: "icons/map.png"; selected: panel.preferences.referenceSheetVisible === true; enabled: !settingsService.busy; Layout.fillWidth: true; hint: "切换定点地图显示，保留已选择的地图"; onClicked: clientCoordinator.toggleReferenceVisibility() }
                    ControlButton { visible: !!panel.layout.display.referencePosition && !panel.editing; objectName: "controlEditReferencePosition"; text: "编辑位置"; hint: "拖动定点地图，完成后保存位置"; implicitHeight: 30; Layout.fillWidth: true; onClicked: clientCoordinator.beginReferenceEdit() }
                }
            }
            OpacityControl { visible: !!panel.layout.display.alignedOpacity; settingKey: "sheetOpacity"; title: "贴合层不透明度" }
            OpacityControl { visible: !!panel.layout.display.referenceOpacity; settingKey: "referenceOpacity"; title: "定点地图透明度" }
        }
    }
    Component {
        id: modeModule
        ColumnLayout {
            spacing: 4
            SeasonSelector {
                objectName: "controlGameContext"
                Layout.fillWidth: true; Layout.topMargin: 8
                seasons: settingsService.seasonOptions
                season: session.appliedSeason; mode: panel.appliedMode
                                allowCurrentContextRequest: !!settingsService.persistedValues
                                    && (settingsService.persistedValues.gameSeason !== session.appliedSeason
                                        || settingsService.persistedValues.gameMode !== session.appliedMode)
                nightmareObjectName: "controlModeNightmare"
                difficultObjectName: "controlModeDifficult"
                enabled: panel.modeAvailable()
                onContextRequested: function(season, mode) { clientCoordinator.requestGameContext(season, mode) }
            }
        }
    }
    Component {
        id: manualMapModule
        ColumnLayout {
            spacing: 4
            ControlButton {
                objectName: "controlPrepareManualAlignment"
                visible: panel.streamingSeason && !panel.snapshot.manualAlignmentSession
                text: "准备手动贴合"; Layout.fillWidth: true
                enabled: panel.available("prepare_manual_alignment")
                hint: "人工选择地图并自动观察当前楼层"
                onClicked: session.dispatch("prepare_manual_alignment")
            }
            KeyHint {
                visible: panel.snapshot.manualAlignmentSession === true
                text: "手动选图后自动识别楼层，识别不确定时会暂停贴合。"
            }
            RowLayout {
                Layout.fillWidth: true; spacing: 4
                ControlButton {
                    objectName: "controlMapSelectionAuto"
                    text: "自动识别"; selected: !panel.manualSelection
                    enabled: !settingsService.busy; Layout.fillWidth: true
                    hint: "打开地图后自动识别本局地图并实时贴合"
                    onClicked: clientCoordinator.setMapSelectionMode("auto")
                }
                ControlButton {
                    objectName: "controlMapSelectionManual"
                    text: "手动选图"; selected: panel.manualSelection
                    enabled: !settingsService.busy; Layout.fillWidth: true
                    hint: "不自动识别，由玩家选择本局地图"
                    onClicked: clientCoordinator.setMapSelectionMode("manual")
                }
            }
            ControlButton {
                objectName: "controlReselectMap"
                text: panel.manualSelection ? "选择本局地图" : "选择地图"
                icon.source: "icons/map.png"; Layout.fillWidth: true
                enabled: panel.available("reselect_map")
                hint: panel.manualSelection ? "打开选图窗，选好后按这张图贴合和显示" : "手动选择待确认地图，不改变作者路线"
                onClicked: clientCoordinator.requestManualMapSelection()
            }
            KeyHint { visible: panel.manualSelection && panel.shortcut("manual-map-picker") !== ""; text: "手动选图快捷键 " + panel.shortcut("manual-map-picker") }
            KeyHint { visible: !panel.available("reselect_map"); text: panel.snapshot.resourceLocked ? "等待资源操作完成" : "正在准备地图资源" }
            GridLayout {
                visible: (panel.snapshot.availableFloors || []).length > 0
                columns: panel.streamingSeason ? 1 : 5
                Layout.fillWidth: true; rowSpacing: 4; columnSpacing: 4
                ControlButton {
                    objectName: "controlManualFloor_auto"
                    visible: panel.streamingSeason && panel.snapshot.automaticFloorObservationAvailable === true
                    text: "自动当前楼层"; selected: !panel.snapshot.manualFloor
                    enabled: panel.available("set_floor"); Layout.fillWidth: true
                    onClicked: session.dispatchWithPayload("set_floor", {floor: "auto"})
                }
                Repeater {
                    model: panel.snapshot.availableFloors || []
                    delegate: ControlButton {
                        required property string modelData
                        objectName: "controlManualFloor_" + modelData
                        visible: !(panel.streamingSeason && panel.snapshot.automaticFloorObservationAvailable === true)
                        text: panel.streamingSeason ? "人工回退 " + panel.floorDisplayLabel(modelData) : panel.floorDisplayLabel(modelData)
                        selected: panel.streamingSeason ? String(panel.snapshot.manualFloor || "") === modelData : String(panel.snapshot.manualFloor || panel.snapshot.floor) === modelData
                        enabled: panel.available("set_floor"); implicitWidth: 50; Layout.fillWidth: true
                        onClicked: session.dispatchWithPayload("set_floor", {floor: modelData})
                    }
                }
                ControlButton { visible: !(panel.streamingSeason && panel.snapshot.automaticFloorObservationAvailable === true); text: "切换"; implicitWidth: 54; enabled: panel.available("cycle_floor"); onClicked: session.dispatch("cycle_floor") }
            }
            ControlButton {
                objectName: "controlFitManualFrame"
                visible: panel.snapshot.manualAlignmentSession === true
                text: "贴合当前画面"; Layout.fillWidth: true
                enabled: panel.available("fit_manual_frame")
                onClicked: session.dispatch("fit_manual_frame")
            }
        }
    }
    Component {
        id: recognitionModule
        ColumnLayout {
            spacing: 4
            ComboBox {
                objectName: "controlCandidateSelection"
                Layout.fillWidth: true; Layout.topMargin: 6
                model: panel.snapshot.candidateRows || []; textRole: "name"
                currentIndex: typeof panel.snapshot.selectedCandidateIndex === "number" ? panel.snapshot.selectedCandidateIndex : -1
                enabled: panel.available("select_candidate") && count > 0
                displayText: count > 0 && currentIndex >= 0 ? "候选：" + currentText : "尚无候选"
                font.family: "Microsoft YaHei UI"; font.pixelSize: 13
                Accessible.name: "选择识别候选地图"
                onActivated: function(index) { panel.chooseCandidate(index, model[index]) }
            }
            Label {
                visible: panel.snapshot.manualMapLockEnabled === true && panel.snapshot.identityLocked !== true
                text: "手动锁图：选中候选后确认，路线才会显示。"
                color: "#536783"; font.family: "Microsoft YaHei UI"; font.pixelSize: 12
                Layout.fillWidth: true; wrapMode: Text.WordWrap
            }
            ControlButton { visible: !panel.compactAutomatic || panel.recoveryExpanded; text: "上一候选"; enabled: panel.available("previous_candidate"); Layout.fillWidth: true; onClicked: session.dispatch("previous_candidate") }
            KeyHint { text: !panel.compactAutomatic || panel.recoveryExpanded ? panel.shortcut("candidate-prev") : "" }
            ControlButton { visible: !panel.compactAutomatic || panel.recoveryExpanded; text: "下一候选"; enabled: panel.available("next_candidate"); Layout.fillWidth: true; onClicked: session.dispatch("next_candidate") }
            KeyHint { text: !panel.compactAutomatic || panel.recoveryExpanded ? panel.shortcut("candidate-next") : "" }
            ControlButton { visible: !panel.compactAutomatic || panel.recoveryExpanded; text: panel.snapshot.candidateProvisionalDisplayEnabled === true ? "人工确认本局地图（可选）" : "确认地图"; enabled: panel.available("confirm_route"); Layout.fillWidth: true; onClicked: session.dispatch("confirm_route") }
            KeyHint { text: !panel.compactAutomatic || panel.recoveryExpanded ? panel.shortcut("confirm-round") : "" }
            ControlButton { objectName: "controlReidentify"; text: panel.snapshot.s1FormalRoundLock && panel.snapshot.identityLocked ? "重新贴合" : "重新识别"; enabled: panel.available("capture_now"); Layout.fillWidth: true; onClicked: session.dispatchWithPayload("capture_now", {forceCatalogue: !(panel.snapshot.s1FormalRoundLock && panel.snapshot.identityLocked)}) }
        }
    }
    Component {
        id: roundModule
        ColumnLayout {
            id: roundControls
            spacing: 2
            readonly property bool active: panel.snapshot.roundActive === true
            readonly property string action: active ? "end_round" : panel.snapshot.roundPreparing === true ? "toggle_round" : "start_round"
            ControlButton {
                objectName: "controlRoundAction"
                Layout.fillWidth: true; Layout.topMargin: 8; implicitHeight: 36
                text: panel.snapshot.roundActionText || (roundControls.active ? "结束本局" : panel.snapshot.roundPreparing === true ? "取消准备" : "开始本局")
                primary: !roundControls.active; enabled: panel.available(roundControls.action)
                onClicked: {
                    if (roundControls.action === "start_round") clientCoordinator.startRound()
                    else session.dispatch(roundControls.action)
                }
            }
            KeyHint { objectName: "controlRoundKeyHint"; text: panel.shortcut("toggle-round") || panel.shortcut(roundControls.active ? "end-round" : "start-round") }
            KeyHint { visible: !panel.available(roundControls.action); text: session.busy ? "正在处理当前操作" : panel.snapshot.resourceLocked ? "等待资源操作完成" : "等待地图资源准备就绪" }
        }
    }
}
