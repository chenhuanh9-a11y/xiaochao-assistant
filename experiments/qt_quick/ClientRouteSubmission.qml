import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Dialog {
    id: root
    objectName: "routeSubmissionDialog"
    readonly property var state: routePlazaService.snapshot
    readonly property var scope: (state.scopeOptions || []).find(option => option.id === state.scopeId)
    property int generation: -1
    property var choices: []
    property string choicesKey: ""
    parent: Overlay.overlay
    anchors.centerIn: parent
    width: Math.min(540, parent ? parent.width - 32 : 540)
    height: Math.min(580, parent ? parent.height - 24 : 580)
    modal: true; focus: true
    closePolicy: Popup.CloseOnEscape
    title: state.editorVersion ? "更新修订" : "投稿路线"
    padding: 0; topPadding: 0; bottomPadding: 0; leftPadding: 0; rightPadding: 0
    Overlay.modal: Rectangle { color: "#440f172a" }
    background: Rectangle { color: "#ffffff"; radius: 16; border.color: "#d6e0ef" }
    header: Item {
        implicitHeight: 72
        RowLayout {
            anchors.fill: parent; anchors.leftMargin: 22; anchors.rightMargin: 16; anchors.topMargin: 18; anchors.bottomMargin: 8
            spacing: 12
            ColumnLayout {
                Layout.fillWidth: true; spacing: 3
                Label { objectName: "submissionHeading"; text: root.title; color: "#142b4b"; font.family: "Microsoft YaHei UI"; font.pixelSize: 17; font.bold: true; Layout.fillWidth: true; elide: Text.ElideRight }
                Label { text: "审核通过后会在路线广场公开"; color: "#526785"; font.family: "Microsoft YaHei UI"; font.pixelSize: 12; Layout.fillWidth: true; elide: Text.ElideRight }
            }
            Button {
                id: closeGlyph
                implicitWidth: 30; implicitHeight: 30; hoverEnabled: true
                Accessible.name: "关闭投稿"
                HoverHandler { cursorShape: Qt.PointingHandCursor }
                onClicked: root.close()
                background: Rectangle { radius: 8; color: closeGlyph.down ? "#dce6fc" : closeGlyph.hovered ? "#edf3fd" : "transparent" }
                contentItem: Text { text: "✕"; color: closeGlyph.hovered ? "#142b4b" : "#526785"; font.pixelSize: 13; horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter }
            }
        }
    }
    footer: Item {
        implicitHeight: 66
        Rectangle { width: parent.width; height: 1; color: "#e6ecf5" }
        RowLayout {
            anchors.fill: parent; anchors.leftMargin: 22; anchors.rightMargin: 22; spacing: 10
            AppButton { objectName: "submissionClose"; text: "关闭"; onClicked: root.close() }
            Item { Layout.fillWidth: true }
            AppButton { objectName: "submissionCancel"; visible: root.state.operation === "submit"; text: "停止投稿"; onClicked: routePlazaService.cancelSubmission() }
            AppButton {
                objectName: "submissionSubmit"; text: root.state.submissionLocked ? "重试本次投稿" : "打包并提交审核"
                primary: true; enabled: !root.state.busy && gallery.count > 0
                onClicked: { root.ownsMessage = true; routePlazaService.submitGallery(gallery.currentValue || "", titleInput.text, description.text) }
            }
        }
    }
    component FieldLabel: Label { color: "#354f75"; font.family: "Microsoft YaHei UI"; font.pixelSize: 12; font.bold: true; Layout.topMargin: 4 }
    onClosed: routePlazaService.closeSubmission()
    // The plaza shares one status line across operations. Show it here only
    // after the player presses submit or once an operation runs or the
    // message changes while this dialog is open, so the list's "找到 N 套路线"
    // is not mistaken for a submission result.
    property bool ownsMessage: false
    property string messageAtOpen: ""
    onAboutToShow: { messageAtOpen = state.message || ""; ownsMessage = !!state.busy }
    onStateChanged: if (visible && (state.busy || (state.message || "") !== messageAtOpen)) ownsMessage = true
    Connections {
        target: routePlazaService
        function onChanged() {
            if (root.state.editorOpen) {
                var key = JSON.stringify(root.state.submissionChoices || [])
                if (key !== root.choicesKey) {
                    var previous = gallery.currentValue
                    root.choicesKey = key
                    root.choices = root.state.submissionChoices || []
                    var index = gallery.indexOfValue(previous)
                    if (index >= 0) gallery.currentIndex = index
                }
            }
            if (root.state.editorOpen && !root.visible) {
                if (root.generation !== root.state.editorGeneration) {
                    root.generation = root.state.editorGeneration
                    titleInput.text = root.state.editorTitle
                    description.text = root.state.editorDescription
                }
                root.open()
            } else if (!root.state.editorOpen && root.visible) root.close()
        }
    }
    contentItem: ScrollView {
        clip: true; contentWidth: availableWidth
        ColumnLayout {
            x: 22; width: parent.width - 44; spacing: 8
            Rectangle {
                visible: !!root.scope
                Layout.topMargin: 2
                implicitWidth: scopeText.implicitWidth + 20; implicitHeight: 26; radius: 13; color: "#eef3fe"
                Label { id: scopeText; anchors.centerIn: parent; text: root.scope ? "投稿范围 · " + root.scope.name : ""; color: "#1f50cc"; font.family: "Microsoft YaHei UI"; font.pixelSize: 12; font.bold: true }
            }
            Label { text: "选择当前场景与难度下的个人图库，填好名称和说明后提交。"; color: "#526785"; font.family: "Microsoft YaHei UI"; font.pixelSize: 12; Layout.fillWidth: true; wrapMode: Text.WordWrap }
            FieldLabel { text: "作品名称（2–48 字）" }
            AppTextField { id: titleInput; objectName: "submissionTitle"; Layout.fillWidth: true; maximumLength: 48; placeholderText: "给路线起个好认的名字"; enabled: !root.state.busy && !root.state.submissionLocked; Accessible.name: "投稿作品名称" }
            FieldLabel { text: "作品说明（最多 500 字）" }
            AppTextArea {
                id: description; objectName: "submissionDescription"
                Layout.fillWidth: true; Layout.preferredHeight: 96
                placeholderText: "说说走法、关键点或适合的场景（可不填）"
                enabled: !root.state.busy && !root.state.submissionLocked
                Accessible.name: "投稿作品说明"
                onTextChanged: { if (text.length > 500) text = text.slice(0, 500) }
            }
            FieldLabel { text: "本机个人图库" }
            AppComboBox {
                id: gallery; objectName: "submissionGallery"; Layout.fillWidth: true
                model: root.choices; textRole: "name"; valueRole: "id"
                enabled: !root.state.busy && !root.state.submissionLocked
                Accessible.name: "选择要投稿的图库"
            }
            Label { visible: gallery.count === 0; text: "还没有个人图库。先到「自定义」页复制或新建一个图库并保存路线。"; color: "#526785"; font.family: "Microsoft YaHei UI"; font.pixelSize: 12; Layout.fillWidth: true; wrapMode: Text.WordWrap }
            AppProgressBar {
                objectName: "submissionProgress"; Layout.fillWidth: true
                visible: root.state.operation === "submit"
                from: 0; to: root.state.progress.total || 1; value: root.state.progress.sent || 0
                indeterminate: !root.state.progress.total
            }
            Label { objectName: "submissionStatus"; visible: text !== ""; text: root.ownsMessage ? (root.state.message || "") : ""; color: root.state.error ? "#b8364a" : "#526785"; font.family: "Microsoft YaHei UI"; font.pixelSize: 12; Layout.fillWidth: true; wrapMode: Text.WordWrap }
            Item { Layout.fillWidth: true; implicitHeight: 6 }
        }
    }
}
