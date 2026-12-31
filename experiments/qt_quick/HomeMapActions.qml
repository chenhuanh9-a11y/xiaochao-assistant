import QtQuick
import QtQuick.Controls.Basic

// Keep manual selection discoverable; occasional actions stay in a local menu.
Flow {
    id: actions
    spacing: 8
    readonly property bool streamingSeason: session.snapshot.usesCandidatePoolLock === true || session.snapshot.season !== "s0"
    readonly property bool manualActions: !streamingSeason
        || session.snapshot.manualAlignmentSession === true
    readonly property var floors: !manualActions ? []
        : streamingSeason && session.snapshot.automaticFloorObservationAvailable === true
        ? ["auto"] : session.snapshot.availableFloors || []
    function available(action) {
        var state = session.snapshot
        return !!state.commands && !!state.commands[action] && state.commands[action].available
            && !session.busy && !state.resourceLocked
    }
    function floorText(floor) {
        if (floor === "auto") return "自动当前楼层"
        var text = String(floor || "")
        var label = /^-[1-9][0-9]*$/.test(text) ? "B" + Math.abs(Number(text))
            : /^[BF]/i.test(text) ? text.toUpperCase()
            : /^[1-9][0-9]*$/.test(text) ? "F" + text : text
        if (streamingSeason) return "回退目标 " + label
        return "目标楼层 " + label
    }
    AppButton {
        objectName: "homeSelectMap"
        // Manual alignment is a separate session in package seasons. Keep
        // this same button when the worker finishes preparing the catalog.
        readonly property bool prepare: !actions.manualActions && !!session.snapshot.commands
            && !!session.snapshot.commands.prepare_manual_alignment
            && session.snapshot.commands.prepare_manual_alignment.available
        visible: actions.manualActions || prepare
        text: prepare ? "准备手动贴合" : "选择地图"
        enabled: !session.snapshot.contextPending
            && actions.available(prepare ? "prepare_manual_alignment" : "reselect_map")
        onClicked: {
            if (prepare) session.dispatch("prepare_manual_alignment")
            else if (actions.manualActions) clientCoordinator.requestManualMapSelection()
        }
    }
    AppButton {
        id: moreButton
        objectName: "homeMapMore"; text: "更多"
        Accessible.name: "更多本局操作"
        onClicked: moreMenu.open()
        Menu {
            id: moreMenu
            objectName: "homeMapMoreMenu"
            y: moreButton.height
            closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
            MenuItem {
                objectName: "homeRecapture"; text: "回游戏并重新识别"
                enabled: actions.available("capture_now")
                onTriggered: clientCoordinator.recaptureFromMain()
            }
            MenuSeparator { visible: actions.floors.length > 0 }
            Instantiator {
                model: actions.floors
                delegate: MenuItem {
                    required property string modelData
                    objectName: "homeFloor_" + modelData
                    text: actions.floorText(modelData)
                    enabled: actions.available("set_floor")
                    onTriggered: session.dispatchWithPayload("set_floor", {floor: modelData})
                }
                onObjectAdded: function(index, object) { moreMenu.insertItem(index + 2, object) }
                onObjectRemoved: function(index, object) { moreMenu.removeItem(object) }
            }
        }
    }
}
