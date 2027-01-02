pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Dialogs
import QtQuick.Layouts
import QtQuick.Window

Item {
    id: root
    implicitWidth: 1000
    implicitHeight: 680
    property bool embedded: false
    readonly property var state: customGalleryService.snapshot
    readonly property string readOnlyLabel: state.source ? "下载的图库只读" : "默认图库只读"
    readonly property bool editing: state.editing || false
    readonly property bool showPointNumbers: settingsService && settingsService.persistedValues.routePointNumbers || false
    property real savedMapsScrollY: 0
    property real savedPointsScrollY: 0
    property int prevPointCount: 0
    property string prevMapId: ""
    property string prevGalleryKey: ""
    readonly property var routeLength: state.routeLength || ({})
    readonly property var pointSegments: routeLength.pointSegments || []
    property int selectedSegmentEnd: -1
    property string lastSelectionKey: ""
    readonly property var selectedSegment: (selectedSegmentEnd >= 0
        && selectedSegmentEnd < pointSegments.length
        && pointSegments[selectedSegmentEnd]
        && pointSegments[selectedSegmentEnd].hasSegment) ? pointSegments[selectedSegmentEnd] : null
    function restoreMapsScroll() {
        Qt.callLater(function() {
            if (!maps || root.editing) return
            var maxY = Math.max(0, maps.contentHeight - maps.height)
            maps.contentY = Math.max(0, Math.min(root.savedMapsScrollY, maxY))
        })
    }
    function restorePointsScroll(scrollToEnd) {
        Qt.callLater(function() {
            if (!points || !root.editing) return
            if (scrollToEnd) {
                points.positionViewAtEnd()
                root.savedPointsScrollY = points.contentY
            } else {
                var maxY = Math.max(0, points.contentHeight - points.height)
                points.contentY = Math.max(0, Math.min(root.savedPointsScrollY, maxY))
            }
        })
    }
    onEditingChanged: {
        if (!editing) restoreMapsScroll()
    }
    onShowPointNumbersChanged: drawing.requestPaint()
    onSelectedSegmentEndChanged: drawing.requestPaint()
    // S1 room names / minecarts (display only, never saved into routes or exports).
    readonly property bool showLandmarkRooms: !settingsService || settingsService.persistedValues.mapLandmarkRooms !== false
    readonly property bool showLandmarkMinecarts: !settingsService || settingsService.persistedValues.mapLandmarkMinecarts !== false
    readonly property bool landmarkScope: root.state.season === "s1"
    onShowLandmarkRoomsChanged: drawing.requestPaint()
    onShowLandmarkMinecartsChanged: drawing.requestPaint()
    function drawLandmarks(ctx, scale) {
        // Same as Android custom-map-landmarks.js draw(): constant on-screen size,
        // white bold text with a dark outline, the yellow minecart icon.
        var items=root.state.landmarks || [], w=root.state.imageWidth, h=root.state.imageHeight
        if (!items.length || w <= 0 || h <= 0) return
        var screenSize=Math.round(Math.max(10.5, Math.min(15, Math.max(w,h)*.0105*scale)))
        var size=screenSize/scale
        ctx.save(); ctx.textAlign="center"; ctx.textBaseline="middle"
        for (var i=0; i<items.length; ++i) {
            var item=items[i], cart=item.kind === "minecart"
            if (cart ? !root.showLandmarkMinecarts : !root.showLandmarkRooms) continue
            if (cart) {
                var icon=item.drawIcon !== false, cx=item.x, cy=item.y, r=0
                if (icon) {
                    var iconScale=.70
                    r=Math.max(9, Math.min(14, Math.max(w,h)*.012*scale))*iconScale/scale
                    ctx.strokeStyle="#263847"; ctx.fillStyle="#ffd36f"; ctx.lineWidth=1.5*iconScale/scale; ctx.lineJoin="round"
                    ctx.beginPath(); ctx.moveTo(cx-r,cy-r*.4); ctx.lineTo(cx+r,cy-r*.4); ctx.lineTo(cx+r*.72,cy+r*.5); ctx.lineTo(cx-r*.72,cy+r*.5); ctx.closePath(); ctx.fill(); ctx.stroke()
                    ctx.fillStyle="#b7c9d5"
                    ctx.beginPath(); ctx.moveTo(cx-r*.85,cy-r*.45); ctx.lineTo(cx-r*.45,cy-r); ctx.lineTo(cx-r*.05,cy-r*.42); ctx.closePath(); ctx.fill(); ctx.stroke()
                    ctx.beginPath(); ctx.moveTo(cx-r*.15,cy-r*.42); ctx.lineTo(cx+r*.35,cy-r*1.05); ctx.lineTo(cx+r*.83,cy-r*.42); ctx.closePath(); ctx.fill(); ctx.stroke()
                    ctx.fillStyle="#263847"; ctx.beginPath(); ctx.arc(cx-r*.6,cy+r*.8,r*.23,0,Math.PI*2); ctx.fill()
                    ctx.beginPath(); ctx.arc(cx+r*.6,cy+r*.8,r*.23,0,Math.PI*2); ctx.fill()
                    ctx.beginPath(); ctx.moveTo(cx-r*1.15,cy+r*1.1); ctx.lineTo(cx+r*1.15,cy+r*1.1); ctx.stroke()
                }
                if (item.caption) {
                    var cartSize=Math.max(10.5, Math.min(15, Math.max(w,h)*.0105*scale))*.80/scale
                    // Measure at a fixed integer font size, then scale to the fractional screen size.
                    var unit=cartSize/64, offset=item.captionOffset || [0,0], baseY=cy
                    ctx.save()
                    ctx.font="bold 64px sans-serif"
                    var textWidth=ctx.measureText(item.caption).width*unit
                    var cw=Math.min(w/2-1, textWidth/2+1/scale), padding=cartSize*.6
                    if (icon) {
                        var below=cy+r*1.1+cartSize*.65
                        baseY=below <= h-padding ? below : cy-r*1.05-cartSize*.55
                    }
                    var tx=Math.max(cw+1, Math.min(w-cw-1, cx+offset[0]))
                    var ty=Math.max(padding, Math.min(h-padding, baseY+offset[1]))
                    ctx.translate(tx,ty)
                    ctx.scale(unit*Math.min(1, Math.max(1, cw*2)/Math.max(1,textWidth)),unit)
                    ctx.lineJoin="round"; ctx.strokeStyle="#203b51"; ctx.lineWidth=1.8*.80/(scale*unit)
                    ctx.strokeText(item.caption, 0, 0); ctx.fillStyle="#ffffff"; ctx.fillText(item.caption, 0, 0)
                    ctx.restore()
                }
            } else {
                ctx.save(); ctx.scale(1/scale, 1/scale)
                ctx.font="bold "+screenSize+"px sans-serif"
                var lines=item.label.match(/.{1,6}/g) || [item.label], widest=0
                for (var j=0; j<lines.length; ++j) widest=Math.max(widest, ctx.measureText(lines[j]).width)
                var half=Math.min(w*scale/2-1, widest/2+1), edge=screenSize*(lines.length+1)/2
                var x=Math.max(half+1, Math.min(w*scale-half-1, item.x*scale)), y=Math.max(edge, Math.min(h*scale-edge, item.y*scale))
                ctx.lineJoin="round"; ctx.strokeStyle="#203b51"; ctx.lineWidth=1.8
                for (var k=0; k<lines.length; ++k) {
                    var ly=y+(k-(lines.length-1)/2)*screenSize*1.05
                    ctx.strokeText(lines[k], x, ly); ctx.fillStyle="#ffffff"; ctx.fillText(lines[k], x, ly)
                }
                ctx.restore()
            }
        }
        ctx.restore()
    }
    function selectedIndex(rows, id) {
        for (var i=0; i<rows.length; ++i) if (rows[i].id === id) return i
        return -1
    }
    function floorLabel(id) {
        var rows = root.state.floors || []
        for (var i=0; i<rows.length; ++i) if (rows[i].id === id) return rows[i].name
        return id + "层"
    }
    function pointCaption(index, point) {
        if (!point) return ""
        var rows = root.state.points || []
        var seen = 0
        for (var i = 0; i <= index && i < rows.length; ++i)
            if (rows[i].floor === point.floor) seen++
        if (seen < 1) seen = 1
        var kind = point.kind === "room" ? "房间" : "必经点"
        // The map numbers each floor from 1. The first target is the route
        // start; a start flag on it does not open a new segment.
        var start = index > 0 && point.start ? "起点 · " : ""
        var local = (index + 1) === seen ? "" : " · 本层 " + seen
        return (index + 1) + ". " + root.floorLabel(point.floor) + local + " " + start + kind
    }
    function comparisonText(rows) {
        if (!rows || !rows.length) return ""
        var parts = []
        var limit = Math.min(rows.length, 3)
        for (var i = 0; i < limit; ++i) {
            var item = rows[i]
            parts.push(item.galleryName + " " + (item.error ? "待规划" : (item.totalText || "0 格")))
        }
        if (rows.length > limit) parts.push("等 " + rows.length + " 个图库")
        return "同图参考：" + parts.join(" · ")
    }
    function segmentBreakdownText(seg) {
        if (!seg) return ""
        var title = "已选第 " + seg.fromNumber + "→" + seg.toNumber + " 段：" + (seg.text || "0 格")
        if (seg.crossFloor) {
            var fl = seg.floors || []
            if (fl.length > 0) {
                var detail = []
                for (var i = 0; i < fl.length; ++i) detail.push(fl[i].name + " " + fl[i].text)
                return title + "（" + detail.join(" + ") + "，跨层不计）"
            }
            return title + "（跨层跳转不计）"
        }
        return title
    }
    function syncSegmentSelection() {
        var key = (root.state.scopeId || "") + "|" + (root.state.selectedGallery || "") + "|" + (root.state.selectedMap || "")
        if (key !== root.lastSelectionKey) {
            root.lastSelectionKey = key
            root.selectedSegmentEnd = -1
            return
        }
        if (root.selectedSegmentEnd >= 0) {
            var segs = root.pointSegments
            if (root.selectedSegmentEnd >= segs.length || !segs[root.selectedSegmentEnd] || !segs[root.selectedSegmentEnd].hasSegment) {
                root.selectedSegmentEnd = -1
            }
        }
    }
    function askName(operation, initial) {
        nameDialog.operation = operation
        nameField.text = initial
        nameDialog.open()
        nameField.forceActiveFocus()
    }
    Connections {
        target: customGalleryService
        function onChanged() {
            root.syncSegmentSelection()
            drawing.requestPaint()
            var gKey = (root.state.scopeId || "") + "|" + (root.state.selectedGallery || "")
            if (gKey !== root.prevGalleryKey) {
                root.prevGalleryKey = gKey
                root.savedMapsScrollY = 0
            }
            var curMap = root.state.selectedMap || ""
            var newPts = (root.state.points || []).length
            if (root.editing) {
                if (curMap !== root.prevMapId) {
                    root.prevMapId = curMap
                    root.prevPointCount = newPts
                    root.savedPointsScrollY = 0
                } else {
                    var added = newPts > root.prevPointCount
                    root.prevPointCount = newPts
                    root.restorePointsScroll(added)
                }
            } else {
                root.restoreMapsScroll()
            }
        }
        function onConfirmationRequested(title, message) {
            confirmation.title=title; confirmationMessage.text=message; confirmation.open()
        }
    }
    ColumnLayout {
        anchors.fill: parent
        spacing: 12
        RowLayout {
            visible: !root.embedded || root.editing
            Layout.fillWidth: true
            AppButton { objectName: "customBackToGalleries"; visible: root.editing; text: "返回图库"; enabled: !root.state.busy && !root.state.pendingKind; onClicked: customGalleryService.browseGalleries() }
            Label { text: root.editing ? root.state.mapName || "地图编辑" : "自定义图库"; color: "#142b4b"; font.pixelSize: root.embedded ? 18 : 24; font.bold: true; Layout.fillWidth: true; elide: Text.ElideRight }
            ComboBox {
                visible: root.editing
                objectName: "customMapChoice"
                Layout.preferredWidth: 180
                model: root.state.maps; textRole: "name"; valueRole: "id"
                currentIndex: root.selectedIndex(root.state.maps, root.state.selectedMap)
                enabled: !root.state.busy && !root.state.pendingKind
                onActivated: customGalleryService.selectMap(currentValue)
            }
            AppButton { visible: !root.embedded; text: "刷新"; objectName: "customRefresh"; enabled: !root.state.busy; onClicked: customGalleryService.refresh() }
        }
        RowLayout {
            visible: !root.embedded
            Layout.fillWidth: true
            Label { text: "场景与难度"; color: "#526785" }
            ComboBox {
                objectName: "customRouteScope"
                Layout.fillWidth: true
                model: root.state.scopeOptions || []
                textRole: "name"; valueRole: "id"
                currentIndex: root.selectedIndex(root.state.scopeOptions || [], root.state.scopeId)
                enabled: !root.state.busy && !root.state.pendingKind
                onActivated: customGalleryService.selectScope(currentValue)
            }
        }
        Label { visible: !root.editing; text: "选择图库，再点地图排好路线。修改会自动保存。"; color: "#526785"; Layout.fillWidth: true; wrapMode: Text.WordWrap }
        RowLayout {
            visible: root.editing; Layout.fillWidth: true; spacing: 10
            RoutePointNumbersSwitch {}
            Label { text: "每层从 1 开始 · 重复选点合并显示"; color: "#526785"; Layout.fillWidth: true; wrapMode: Text.WordWrap }
            Label { visible: !!root.state.supportsTrueRooms; text: "底图描边"; color: "#526785" }
            ComboBox {
                objectName: "customThemeChoice"
                visible: !!root.state.supportsTrueRooms
                Layout.preferredWidth: 112
                model: root.state.themes || []
                textRole: "name"; valueRole: "id"
                currentIndex: root.selectedIndex(root.state.themes || [], root.state.theme || "original")
                enabled: !root.state.busy && !root.state.pendingKind && !root.state.readonly
                ToolTip.visible: hovered; ToolTip.delay: 300
                ToolTip.text: root.state.readonly ? root.readOnlyLabel + "，复制后可开启底图描边" : "在原版底图上叠加房间与走道描边（保留全部图标，并同步到游戏浮层）"
                onActivated: customGalleryService.setTheme(currentValue)
            }
            Label { visible: root.landmarkScope; text: "地图标注"; color: "#354f75" }
            MapLandmarkSwitch { visible: root.landmarkScope; settingKey: "mapLandmarkRooms"; text: "重点房间" }
            MapLandmarkSwitch { visible: root.landmarkScope; settingKey: "mapLandmarkMinecarts"; text: "矿车位置" }
        }
        Label { visible: settingsService && (settingsService.loadFailed || settingsService.message.indexOf("失败") >= 0); text: settingsService ? settingsService.message : ""; color: "#b91c1c"; Layout.fillWidth: true; wrapMode: Text.WordWrap }
        RowLayout {
            visible: !root.editing
            Layout.fillWidth: true; Layout.fillHeight: true; spacing: 12
            Rectangle {
                Layout.preferredWidth: 180; Layout.minimumWidth: 180; Layout.maximumWidth: 180; Layout.fillHeight: true
                color: "white"; radius: 16; border.width: 1; border.color: "#e3e9f3"
                ColumnLayout {
                    anchors.fill: parent; anchors.margins: 10; spacing: 10
                    Label { text: "图库"; color: "#183a73"; font.pixelSize: 15; font.bold: true; padding: 4 }
                    ListView {
                        id: galleries
                        objectName: "customGalleryChoice"
                        Layout.fillWidth: true; Layout.fillHeight: true
                        clip: true; spacing: 4; model: root.state.galleries
                        ScrollBar.vertical: ScrollBar {}
                        delegate: AppButton {
                            required property var modelData
                            width: galleries.width; text: modelData.name; selected: modelData.id === root.state.selectedGallery
                            Accessible.description: modelData.readonly ? "只读图库，可复制后编辑" : "可编辑图库"
                            enabled: !root.state.busy && !root.state.pendingKind
                            onClicked: customGalleryService.selectGallery(modelData.id)
                        }
                    }
                    GridLayout {
                        columns: 2; columnSpacing: 6; rowSpacing: 6; Layout.fillWidth: true
                        AppButton { variant: "outline"; text: "新建"; Layout.fillWidth: true; implicitWidth: 74; enabled: !root.state.busy && !root.state.dataError; onClicked: root.askName("create", "我的路线") }
                        AppButton { variant: "outline"; text: "复制"; Layout.fillWidth: true; implicitWidth: 74; enabled: !root.state.busy && !root.state.dataError; onClicked: root.askName("copy", (root.state.galleryName || "我的路线") + "副本") }
                        AppButton { variant: "outline"; text: "改名"; Layout.fillWidth: true; implicitWidth: 74; enabled: !root.state.busy && !root.state.readonly; onClicked: root.askName("rename", root.state.galleryName) }
                        AppButton { variant: "danger"; text: "删除"; Layout.fillWidth: true; implicitWidth: 74; enabled: !root.state.busy && !!root.state.canDelete; onClicked: customGalleryService.requestDeleteGallery() }
                        AppButton { variant: "outline"; text: "导入"; Layout.fillWidth: true; implicitWidth: 74; enabled: !root.state.busy; onClicked: importPicker.open() }
                        AppButton { objectName: "customExportGallery"; variant: "outline"; text: "导出"; Layout.fillWidth: true; implicitWidth: 74; enabled: !root.state.busy && !root.state.pendingKind; onClicked: exportPicker.open() }
                    }
                }
            }
            Rectangle {
                Layout.fillWidth: true; Layout.fillHeight: true
                color: "white"; radius: 16; border.width: 1; border.color: "#e3e9f3"
                ColumnLayout {
                    anchors.fill: parent; anchors.margins: 16; spacing: 8
                    RowLayout {
                        Layout.fillWidth: true
                        Label { text: root.state.galleryName || "图库"; font.pixelSize: 18; font.bold: true; color: "#142b4b"; Layout.fillWidth: true; elide: Text.ElideRight }
                        AppButton {
                            text: root.state.inUse === root.state.selectedGallery ? "停止使用" : "在游戏中使用"
                            primary: true; enabled: root.state.canUse && root.state.available && !root.state.busy
                            onClicked: customGalleryService.useGallery()
                        }
                    }
                    Label { text: "已绘制 " + (root.state.drawnCount || 0) + " / " + (root.state.mapCount || 0) + " 张地图" + (root.state.source ? " · 来自路线广场（作者 " + (root.state.source.author || "匿名") + "），只读，复制后即可编辑" : root.state.readonly ? " · 默认图库只读，复制后即可编辑" : " · 选择地图继续编辑"); color: "#526785"; wrapMode: Text.WordWrap; Layout.fillWidth: true }
                    Label {
                        objectName: "customGalleryLengthHint"
                        text: "长度单位「格」：" + (root.state.routeLengthUnitDescription || "按本图比例估算，仅用于同一张图内比较（跨层不计）")
                        color: "#6b7f9c"; font.pixelSize: 11; wrapMode: Text.WordWrap; Layout.fillWidth: true
                    }
                    GridView {
                        id: maps
                        objectName: "customMapGrid"
                        Layout.fillWidth: true; Layout.fillHeight: true
                        clip: true; model: root.state.maps
                        cellWidth: Math.max(156, Math.floor(width / Math.max(1, Math.floor(width / 156))))
                        cellHeight: 198; cacheBuffer: 396
                        ScrollBar.vertical: ScrollBar {}
                        delegate: Button {
                            id: tile
                            objectName: "customMapCard_" + modelData.id
                            required property var modelData
                            width: maps.cellWidth - 8; height: maps.cellHeight - 8
                            focusPolicy: Qt.StrongFocus; hoverEnabled: true
                            ToolTip.visible: hovered && !!modelData.routeLengthTooltip
                            ToolTip.delay: 300
                            ToolTip.text: modelData.routeLengthTooltip || ""
                            Accessible.name: modelData.name + (modelData.drawn ? ("，已绘制，" + (modelData.routeLengthText || "0 格")) : "，未绘制")
                            enabled: !root.state.busy && !root.state.pendingKind
                            background: Rectangle { radius: 8; color: tile.down ? "#dce8ff" : tile.hovered ? "#e7effc" : "#f3f6fc"; border.color: tile.activeFocus ? "#2f66eb" : "#d6e0ef"; border.width: tile.activeFocus ? 2 : 1 }
                            contentItem: Column {
                                spacing: 3
                                Image { width: 126; height: 126; anchors.horizontalCenter: parent.horizontalCenter; source: tile.modelData.thumbnailUrl; asynchronous: true; cache: true; fillMode: Image.PreserveAspectFit; sourceSize.width: 264; sourceSize.height: 264 }
                                Text { width: parent.width; text: tile.modelData.name; color: "#142b4b"; font.pixelSize: 12; horizontalAlignment: Text.AlignHCenter; elide: Text.ElideRight }
                                Text {
                                    objectName: "customMapCardLength_" + tile.modelData.id
                                    width: parent.width
                                    text: tile.modelData.thumbnailError
                                          ? "资源待检查"
                                          : tile.modelData.drawn
                                            ? (tile.modelData.routeLengthError ? "已绘制 · 路径待调整" : ("已绘制 · " + (tile.modelData.routeLengthText || "0 格")))
                                            : "未绘制"
                                    color: tile.modelData.routeLengthError ? "#a34837" : tile.modelData.drawn ? "#17775a" : "#526785"
                                    font.pixelSize: 11; font.bold: !!tile.modelData.drawn && !tile.modelData.routeLengthError
                                    horizontalAlignment: Text.AlignHCenter; elide: Text.ElideRight
                                }
                                Text {
                                    objectName: "customMapCardFloors_" + tile.modelData.id
                                    visible: !!tile.modelData.drawn && !!tile.modelData.routeLengthFloorText
                                    width: parent.width
                                    text: tile.modelData.routeLengthFloorText || ""
                                    color: "#526785"; font.pixelSize: 10
                                    horizontalAlignment: Text.AlignHCenter; elide: Text.ElideRight
                                }
                            }
                            onClicked: {
                                root.savedMapsScrollY = maps.contentY
                                customGalleryService.selectMap(modelData.id)
                            }
                        }
                    }
                    Label { visible: !root.state.mapCount; text: root.state.libraryMessage || "自定义地图资源尚未安装"; color: "#526785"; wrapMode: Text.WordWrap; Layout.fillWidth: true }
                }
            }
        }
        RowLayout {
            visible: root.editing
            Layout.fillWidth: true; Layout.fillHeight: true; spacing: 12
            Rectangle {
                Layout.fillWidth: true; Layout.fillHeight: true
                color: "white"; radius: 16; border.width: 1; border.color: "#e3e9f3"
                ColumnLayout {
                    anchors.fill: parent; anchors.margins: 12; spacing: 8
                    RowLayout {
                        Layout.fillWidth: true; spacing: 6
                        ComboBox {
                            objectName: "customFloorChoice"
                            Layout.preferredWidth: 84
                            model: root.state.floors; textRole: "name"; valueRole: "id"
                            currentIndex: root.selectedIndex(root.state.floors, root.state.selectedFloor)
                            enabled: !root.state.busy && !root.state.pendingKind
                            onActivated: customGalleryService.selectFloor(currentValue)
                        }
                        Repeater {
                            model: root.state.colors
                            delegate: Button {
                                id: swatch
                                required property var modelData
                                implicitWidth: 26; implicitHeight: 32
                                focusPolicy: Qt.StrongFocus; hoverEnabled: true
                                Accessible.name: "路线颜色：" + modelData.name
                                ToolTip.visible: hovered; ToolTip.text: modelData.name
                                enabled: !root.state.busy && !root.state.pendingKind && !root.state.readonly
                                contentItem: Item { Rectangle { anchors.centerIn: parent; width: 17; height: 17; radius: 8.5; color: swatch.modelData.value; border.color: "#8da4c4" } }
                                background: Rectangle { radius: 6; color: swatch.hovered ? "#e7effc" : "transparent"; border.color: swatch.activeFocus || root.state.color === swatch.modelData.value ? "#2f66eb" : "transparent"; border.width: 2 }
                                onClicked: customGalleryService.setColor(modelData.value)
                            }
                        }
                        Rectangle { width: 1; height: 20; color: "#d6e0ef" }
                        Repeater {
                            model: root.state.lineWidths || []
                            delegate: AppButton {
                                required property var modelData
                                variant: "segment"
                                text: modelData.name
                                implicitWidth: 34; implicitHeight: 30; padding: 4
                                selected: (root.state.lineWidth || "normal") === modelData.id
                                enabled: !root.state.busy && !root.state.pendingKind && !root.state.readonly
                                ToolTip.visible: hovered; ToolTip.text: "路线粗细：" + modelData.name
                                onClicked: customGalleryService.setLineWidth(modelData.id)
                            }
                        }
                        Item { Layout.fillWidth: true }
                        AppButton {
                            variant: "outline"
                            text: root.state.newStart ? "取消新起点" : "新起点"; implicitWidth: 86
                            enabled: !root.state.readonly && !root.state.busy
                            ToolTip.visible: hovered; ToolTip.delay: 300
                            ToolTip.text: "从下一个点开始另起一段独立路线（跨楼层画线时也可先点此按钮）"
                            onClicked: customGalleryService.toggleNewStart()
                        }
                    }
                    Rectangle {
                        objectName: "customRouteLengthPanel"
                        Layout.fillWidth: true
                        implicitHeight: lengthCol.implicitHeight + 12
                        radius: 10; color: "#f4f8ff"; border.width: 1; border.color: "#dbe6f7"
                        ColumnLayout {
                            id: lengthCol
                            anchors.fill: parent; anchors.leftMargin: 10; anchors.rightMargin: 10; anchors.topMargin: 6; anchors.bottomMargin: 6
                            spacing: 4
                            Flow {
                                Layout.fillWidth: true
                                spacing: 6
                                Rectangle {
                                    height: 24; width: totalLbl.implicitWidth + 14; radius: 6
                                    color: root.routeLength.error ? "#fdecea" : "#183a73"
                                    Label {
                                        id: totalLbl
                                        objectName: "customRouteTotalLength"
                                        anchors.centerIn: parent
                                        text: (root.routeLength.hasMultiFloorRoute ? "多层总长 " : "路线总长 ") + (root.routeLength.totalText || "0 格")
                                        color: root.routeLength.error ? "#a34837" : "white"
                                        font.pixelSize: 12; font.bold: true
                                    }
                                }
                                Repeater {
                                    model: root.routeLength.floors || []
                                    delegate: Rectangle {
                                        id: floorChip
                                        required property var modelData
                                        readonly property bool activeFloor: modelData.id === root.state.selectedFloor
                                        height: 24; width: floorChipLbl.implicitWidth + 14; radius: 6
                                        color: activeFloor ? "#dce8ff" : "white"
                                        border.width: 1; border.color: activeFloor ? "#2f66eb" : "#d6e0ef"
                                        Label {
                                            id: floorChipLbl
                                            objectName: "customFloorLength_" + floorChip.modelData.id
                                            anchors.centerIn: parent
                                            text: floorChip.modelData.name + " " + floorChip.modelData.text
                                            color: floorChip.activeFloor ? "#142b4b" : (floorChip.modelData.hasLength ? "#354f75" : "#6b7f9c")
                                            font.pixelSize: 11; font.bold: floorChip.activeFloor || !!floorChip.modelData.hasLength
                                        }
                                        MouseArea {
                                            anchors.fill: parent
                                            cursorShape: Qt.PointingHandCursor
                                            enabled: !root.state.busy && !root.state.pendingKind && !floorChip.activeFloor
                                            onClicked: customGalleryService.selectFloor(floorChip.modelData.id)
                                        }
                                    }
                                }
                            }
                            RowLayout {
                                Layout.fillWidth: true; spacing: 8
                                Label {
                                    objectName: "customRouteLengthHint"
                                    text: root.routeLength.unitDescription || "按本图比例估算，仅用于同一张图内比较（跨层不计）"
                                    color: "#5e7494"; font.pixelSize: 11
                                    Layout.fillWidth: true; elide: Text.ElideRight
                                }
                                Label {
                                    objectName: "customRouteComparisons"
                                    visible: (root.state.mapComparisons || []).length > 0
                                    text: root.comparisonText(root.state.mapComparisons)
                                    color: "#183a73"; font.pixelSize: 11; font.bold: true
                                    elide: Text.ElideRight
                                    Layout.maximumWidth: 320
                                }
                            }
                            Rectangle {
                                objectName: "customSelectedSegmentBar"
                                visible: root.selectedSegment !== null
                                Layout.fillWidth: true
                                implicitHeight: segRow.implicitHeight + 6
                                radius: 6; color: "#fff8db"; border.width: 1; border.color: "#ebd075"
                                RowLayout {
                                    id: segRow
                                    anchors.fill: parent; anchors.leftMargin: 8; anchors.rightMargin: 6; anchors.topMargin: 3; anchors.bottomMargin: 3
                                    spacing: 6
                                    Label {
                                        objectName: "customSelectedSegmentText"
                                        text: root.segmentBreakdownText(root.selectedSegment)
                                        color: "#6b4d00"; font.pixelSize: 11; font.bold: true
                                        Layout.fillWidth: true; elide: Text.ElideRight
                                    }
                                    AppButton {
                                        objectName: "customClearSelectedSegment"
                                        text: "取消"
                                        implicitWidth: 44; implicitHeight: 22
                                        onClicked: root.selectedSegmentEnd = -1
                                    }
                                }
                            }
                        }
                    }
            Rectangle {
                id: mapArea
                Layout.fillWidth: true; Layout.fillHeight: true
                Layout.preferredWidth: 720; Layout.minimumWidth: 200
                radius: 12; color: "#e8eff9"; clip: true
                Image {
                    id: art
                    objectName: "customMapImage"
                    anchors.fill: parent; anchors.margins: 12
                    readonly property string previewUrl: root.editing ? (root.state.imageUrl || "") : ""
                    property string immediateUrl: ""
                    property bool detachPending: false
                    readonly property bool immediate: !!immediateUrl && immediateUrl === previewUrl
                    source: detachPending ? "" : previewUrl
                    asynchronous: !immediate; cache: !immediate; fillMode: Image.PreserveAspectFit
                    // Gallery thumbnails and the editor share Qt's async reader.
                    // If it stalls, retry this one bounded local preview outside the pending cache.
                    onPreviewUrlChanged: {
                        immediateUrl = ""
                        if (previewRetry.running) previewRetry.restart()
                    }
                    Timer {
                        id: previewRetry
                        interval: 1500
                        running: art.status === Image.Loading && !art.immediate
                                 && art.previewUrl.startsWith("file:") && art.previewUrl.toLowerCase().endsWith(".png")
                                 && root.state.imageWidth > 0 && root.state.imageHeight > 0
                                 && root.state.imageWidth * root.state.imageHeight <= 16000000
                        onTriggered: {
                            if (art.status !== Image.Loading || !root.editing || art.immediate) return
                            art.detachPending = true
                            art.immediateUrl = art.previewUrl
                            art.detachPending = false
                        }
                    }
                    sourceSize.width: 1400
                    onStatusChanged: drawing.requestPaint()
                    onPaintedWidthChanged: drawing.requestPaint()
                    onPaintedHeightChanged: drawing.requestPaint()
                    Canvas {
                        id: drawing
                        objectName: "customRouteCanvas"
                        anchors.fill: parent
                        onPaint: {
                            var ctx=getContext("2d"); ctx.reset()
                            if (art.status !== Image.Ready || root.state.imageWidth <= 0 || art.paintedWidth <= 0 || art.paintedHeight <= 0 || width <= 0 || height <= 0) return
                            var scale=art.paintedWidth/root.state.imageWidth
                            var ox=(width-art.paintedWidth)/2, oy=(height-art.paintedHeight)/2
                            ctx.translate(ox,oy); ctx.scale(scale,scale)
                            var style = root.state.style || {}
                            var outlineColor = style.outlineColor || "#0f1b28"
                            var baseW = style.canvasBaseWidth || 4.2
                            var outlineScale = style.canvasOutlineScale || 1.7
                            var hlOutW = style.highlightOutlineWidth || 7.0
                            var hlStrokeW = style.highlightStrokeWidth || 4.2
                            var hlAlpha = style.highlightFillAlpha !== undefined ? style.highlightFillAlpha : 0.12
                            var highlights=root.state.highlights || []
                            for (var h=0; h<highlights.length; ++h) {
                                var poly=highlights[h].points || []
                                if (poly.length < 3) continue
                                ctx.beginPath()
                                ctx.moveTo(poly[0].x, poly[0].y)
                                for (var hp=1; hp<poly.length; ++hp) ctx.lineTo(poly[hp].x, poly[hp].y)
                                ctx.closePath()
                                ctx.save()
                                ctx.globalAlpha=hlAlpha
                                ctx.fillStyle=highlights[h].color
                                ctx.fill()
                                ctx.restore()
                                ctx.strokeStyle=outlineColor; ctx.lineWidth=hlOutW/scale; ctx.lineJoin="round"
                                ctx.stroke()
                                ctx.strokeStyle=highlights[h].color; ctx.lineWidth=hlStrokeW/scale; ctx.lineJoin="round"
                                ctx.stroke()
                            }
                            var lines=root.state.lines
                            if (root.selectedSegmentEnd >= 0) {
                                ctx.save()
                                ctx.globalAlpha = 0.85
                                for (var h=0; h<lines.length; ++h) {
                                    if (lines[h].segmentEnd !== root.selectedSegmentEnd) continue
                                    var hpts=lines[h].points; if (!hpts.length) continue
                                    ctx.beginPath(); ctx.moveTo(hpts[0].x,hpts[0].y)
                                    for (var hj=1; hj<hpts.length; ++hj) ctx.lineTo(hpts[hj].x,hpts[hj].y)
                                    ctx.strokeStyle="#ffd54f"
                                    ctx.lineWidth=11.5/scale
                                    ctx.lineJoin="round"; ctx.lineCap="round"; ctx.stroke()
                                }
                                ctx.restore()
                            }
                            // Same as custom_maps.draw_route and the Android route: every
                            // dark outline first, then the colours, so crossings keep colour.
                            for (var pass=0; pass<2; ++pass) {
                                for (var i=0; i<lines.length; ++i) {
                                    var pts=lines[i].points; if (!pts.length) continue
                                    var wScale=lines[i].widthScale || 1.0
                                    ctx.beginPath(); ctx.moveTo(pts[0].x,pts[0].y)
                                    for (var j=1; j<pts.length; ++j) ctx.lineTo(pts[j].x,pts[j].y)
                                    ctx.strokeStyle=pass === 0 ? outlineColor : lines[i].color
                                    ctx.lineWidth=(pass === 0 ? baseW * outlineScale * wScale : baseW * wScale)/scale
                                    ctx.lineJoin="round"; ctx.lineCap="round"; ctx.stroke()
                                }
                            }
                            // Divide only shared edges. The original centerline, outline,
                            // selected leg, point order and length are left intact.
                            var shared = root.state.sharedColors || []
                            for (var ri = 0; ri < shared.length; ++ri) {
                                var run = shared[ri], vertices = run.vertices
                                var count = run.colors.length
                                var span = baseW * run.scale / scale
                                for (var lane = 0; lane < count; ++lane) {
                                    var left = span * (lane / count - 0.5)
                                    var right = span * ((lane + 1) / count - 0.5)
                                    var p = vertices[0]
                                    ctx.beginPath()
                                    ctx.moveTo(p[0] + p[2] * left, p[1] + p[3] * left)
                                    for (var v = 1; v < vertices.length; ++v) {
                                        p = vertices[v]
                                        ctx.lineTo(p[0] + p[2] * left, p[1] + p[3] * left)
                                    }
                                    for (var u = vertices.length - 1; u >= 0; --u) {
                                        p = vertices[u]
                                        ctx.lineTo(p[0] + p[2] * right, p[1] + p[3] * right)
                                    }
                                    ctx.closePath()
                                    ctx.fillStyle = run.colors[lane]
                                    ctx.fill()
                                }
                            }
                            // Labels sit above route lines and below the numbered markers.
                            root.drawLandmarks(ctx, scale)
                            if (!root.showPointNumbers) return
                            var numFont = style.numberFontSize || 15
                            var numFill = style.numberFill || "#14334b"
                            var numBorder = style.numberBorder || "#ffe066"
                            var numText = style.numberText || "#ffe873"
                            for (var k=0; k<root.state.markers.length; ++k) {
                                var marker=root.state.markers[k]
                                ctx.font="bold "+(numFont/scale)+"px sans-serif";ctx.textAlign="center";ctx.textBaseline="middle"
                                var half=Math.max(13/scale,ctx.measureText(marker.label).width/2+7/scale)
                                var mx=Math.max(half, Math.min(root.state.imageWidth-half,marker.x))
                                var my=Math.max(14/scale,marker.y-28/scale)
                                ctx.fillStyle=numFill;ctx.fillRect(mx-half,my-12/scale,half*2,24/scale)
                                ctx.strokeStyle=numBorder;ctx.lineWidth=1.4/scale;ctx.strokeRect(mx-half,my-12/scale,half*2,24/scale)
                                ctx.fillStyle=numText;ctx.fillText(marker.label,mx,my)
                            }
                        }
                    }
                    MouseArea {
                        objectName: "customMapDrawingSurface"
                        anchors.fill: parent
                        enabled: !root.state.busy && !root.state.readonly && art.status === Image.Ready
                        onClicked: function(mouse) {
                            var ox=(width-art.paintedWidth)/2, oy=(height-art.paintedHeight)/2
                            if (mouse.x<ox || mouse.y<oy || mouse.x>width-ox || mouse.y>height-oy) return
                            root.savedPointsScrollY = points.contentY
                            customGalleryService.addPoint((mouse.x-ox)*root.state.imageWidth/art.paintedWidth,
                                (mouse.y-oy)*root.state.imageHeight/art.paintedHeight,
                                art.paintedWidth/root.state.imageWidth * Screen.devicePixelRatio)
                        }
                    }
                }
                Label {
                    objectName: "customPreviewStatus"
                    anchors.centerIn: parent; width: parent.width - 40
                    horizontalAlignment: Text.AlignHCenter; wrapMode: Text.WordWrap; color: "#526785"
                    visible: !!art.previewUrl && (art.status === Image.Loading || art.status === Image.Error)
                    text: art.status === Image.Error ? "底图加载失败，请刷新地图资源后重试。" : "正在加载底图…"
                }
                Label { anchors.centerIn: parent; width: parent.width-40; horizontalAlignment: Text.AlignHCenter; wrapMode: Text.WordWrap; color: "#526785"; visible: !root.state.imageUrl; text: root.state.libraryMessage || "请选择一张地图" }
            }
                }
            }
            Rectangle {
                Layout.preferredWidth: root.width < 1000 ? 200 : 236; Layout.minimumWidth: 196; Layout.maximumWidth: 236
                Layout.fillHeight: true; color: "white"; radius: 16; border.width: 1; border.color: "#e3e9f3"
                ColumnLayout {
                    anchors.fill: parent; anchors.margins: 12; spacing: 8
                    Label { text: "目标顺序"; color: "#183a73"; font.pixelSize: 15; font.bold: true }
                    Label {
                        objectName: "customPointHelp"
                        text: root.state.hasFourthDrawing && root.state.selectedFloor === "-4"
                              ? (root.state.readonly ? "分享的 B4 线条不含目标顺序，复制后可叠加新路线。"
                                                     : "原有 B4 线条没有目标点。新画的路线会叠加，重合部分也计入总长。")
                              : "点房间选择目标，点走廊添加必经点。点段长可高亮对应路段。"
                        color: "#526785"; font.pixelSize: 11; wrapMode: Text.WordWrap; Layout.fillWidth: true
                    }
                    ListView {
                        id: points
                        objectName: "customPointList"
                        Layout.fillWidth: true; Layout.fillHeight: true; clip: true
                        model: root.state.points; spacing: 6
                        ScrollBar.vertical: ScrollBar {}
                        delegate: Rectangle {
                            id: pointCard
                            required property int index
                            required property var modelData
                            readonly property var segInfo: (index >= 0 && index < root.pointSegments.length) ? root.pointSegments[index] : null
                            readonly property bool selectable: !!(segInfo && segInfo.hasSegment)
                            readonly property bool isSelected: selectable && root.selectedSegmentEnd === index
                            width: points.width
                            implicitHeight: pointCol.implicitHeight + 8
                            radius: 8
                            color: isSelected ? "#eef4ff" : "transparent"
                            border.width: isSelected ? 1 : 0
                            border.color: "#2f66eb"
                            ColumnLayout {
                                id: pointCol
                                anchors.fill: parent; anchors.margins: 4; spacing: 4
                                RowLayout {
                                    Layout.fillWidth: true; spacing: 4
                                    Label {
                                        text: root.pointCaption(pointCard.index, pointCard.modelData)
                                        color: "#354f75"; font.pixelSize: 12
                                        Layout.fillWidth: true; elide: Text.ElideRight
                                    }
                                    Rectangle {
                                        objectName: "customPointSegmentBadge_" + pointCard.index
                                        visible: pointCard.selectable
                                        height: 20; width: segBadgeLbl.implicitWidth + 10; radius: 5
                                        color: pointCard.isSelected ? "#2f66eb" : "#e8f0fc"
                                        Label {
                                            id: segBadgeLbl
                                            anchors.centerIn: parent
                                            text: pointCard.segInfo
                                                  ? (pointCard.segInfo.crossFloor && pointCard.segInfo.units <= 0
                                                     ? "跨层"
                                                     : ("+" + pointCard.segInfo.text))
                                                  : ""
                                            color: pointCard.isSelected ? "white" : "#183a73"
                                            font.pixelSize: 10; font.bold: true
                                        }
                                        MouseArea {
                                            anchors.fill: parent
                                            cursorShape: Qt.PointingHandCursor
                                            onClicked: root.selectedSegmentEnd = (root.selectedSegmentEnd === pointCard.index ? -1 : pointCard.index)
                                        }
                                    }
                                }
                                RowLayout {
                                    AppButton { variant: "outline"; text: "上移"; implicitWidth: 48; implicitHeight: 28; enabled: pointCard.index>0 && !root.state.readonly && !root.state.busy; onClicked: { root.savedPointsScrollY = points.contentY; customGalleryService.movePoint(pointCard.index,-1) } }
                                    AppButton { variant: "outline"; text: "下移"; implicitWidth: 48; implicitHeight: 28; enabled: pointCard.index<root.state.points.length-1 && !root.state.readonly && !root.state.busy; onClicked: { root.savedPointsScrollY = points.contentY; customGalleryService.movePoint(pointCard.index,1) } }
                                    AppButton { variant: "danger"; text: "移除"; implicitWidth: 48; implicitHeight: 28; enabled: !root.state.readonly && !root.state.busy; onClicked: { root.savedPointsScrollY = points.contentY; customGalleryService.removePoint(pointCard.index) } }
                                }
                                RowLayout {
                                    visible: !root.state.readonly && pointCard.modelData.kind === "room"
                                             && (root.state.roomOutlineFloors || []).indexOf(pointCard.modelData.floor) >= 0
                                    spacing: 4
                                    Label { text: "框色"; color: "#526785"; font.pixelSize: 11 }
                                    Repeater {
                                        model: (root.state.highlightColors || []).filter(function(item) { return !!item.value })
                                        delegate: Button {
                                            id: hlBtn
                                            required property var modelData
                                            readonly property int pointIndex: pointCard.index
                                            readonly property bool activeColor: (pointCard.modelData.highlight || "") === modelData.value
                                            implicitWidth: 22; implicitHeight: 22
                                            hoverEnabled: true
                                            ToolTip.visible: hovered; ToolTip.text: activeColor ? "取消房间高亮框" : ("高亮房间：" + modelData.name)
                                            enabled: !root.state.busy && !root.state.pendingKind
                                            contentItem: Item { Rectangle { anchors.centerIn: parent; width: 14; height: 14; radius: 4; color: hlBtn.modelData.value; border.color: "#354f75"; border.width: 1 } }
                                            background: Rectangle { radius: 5; color: hlBtn.hovered ? "#e7effc" : "transparent"; border.color: hlBtn.activeColor ? "#2f66eb" : "transparent"; border.width: 2 }
                                            onClicked: { root.savedPointsScrollY = points.contentY; customGalleryService.setPointHighlight(hlBtn.pointIndex, hlBtn.activeColor ? "" : hlBtn.modelData.value) }
                                        }
                                    }
                                }
                            }
                        }
                    }
                    AppButton {
                        objectName: "customSplitGap"
                        property int gap: root.state.firstGap || 0
                        visible: root.state.editing && !root.state.readonly && gap > 0
                        enabled: visible && !root.state.busy
                        Layout.fillWidth: true
                        variant: "outline"
                        text: "从第" + (gap + 1) + "点另起"
                        ToolTip.visible: hovered
                        ToolTip.text: "保留所有点，让这两段路线独立。可以撤销。"
                        onClicked: {
                            root.savedPointsScrollY = points.contentY
                            customGalleryService.splitGap(gap)
                        }
                    }
                    RowLayout {
                        AppButton { variant: "outline"; text: "撤销"; Layout.fillWidth: true; implicitWidth: 70; enabled: root.state.canUndo && !root.state.busy; onClicked: customGalleryService.undo() }
                        AppButton { variant: "outline"; text: "重做"; Layout.fillWidth: true; implicitWidth: 70; enabled: root.state.canRedo && !root.state.busy; onClicked: customGalleryService.redo() }
                    }
                    AppButton {
                        objectName: "customMinecartTarget"
                        text: "添加矿车目标"
                        visible: root.showLandmarkMinecarts && !!root.state.hasMinecartTarget && !root.state.readonly
                        enabled: root.state.points.length > 0 && !root.state.busy && !root.state.pendingKind
                        Layout.fillWidth: true
                        onClicked: customGalleryService.addMinecart()
                    }
                    AppButton { variant: "danger"; text: "清空路线"; Layout.fillWidth: true; enabled: (root.state.points.length>0 || !!root.state.hasFourthDrawing) && !root.state.readonly && !root.state.busy; onClicked: customGalleryService.requestClearRoute() }
                    Label { visible: root.state.readonly; text: root.readOnlyLabel + "，复制后即可绘制。"; color: "#526785"; wrapMode: Text.WordWrap; Layout.fillWidth: true }
                    AppButton { visible: root.state.readonly; text: "复制后编辑"; Layout.fillWidth: true; enabled: !root.state.busy && !root.state.dataError; onClicked: root.askName("copy", (root.state.galleryName || "路线") + "副本") }
                }
            }
        }
        Label { text: root.state.busy ? "正在保存或规划…" : (root.state.planError || root.state.message || (root.state.readonly ? root.readOnlyLabel + "，可复制后编辑" : "路线修改后自动保存")); wrapMode: Text.WordWrap; Layout.fillWidth: true; color: root.state.planError ? "#a34837" : "#526785" }
    }
    Dialog {
        id: nameDialog
        parent: root; anchors.centerIn: parent; width: 350; modal: true
        property string operation: ""
        title: "图集名称"
        standardButtons: Dialog.Ok | Dialog.Cancel
        TextField { id: nameField; objectName: "customGalleryName"; width: parent.width; maximumLength: 24; selectByMouse: true }
        onAccepted: {
            if (operation === "create") customGalleryService.createGallery(nameField.text)
            else if (operation === "copy") customGalleryService.copyGallery(nameField.text)
            else if (operation === "rename") customGalleryService.renameGallery(nameField.text)
        }
    }
    Dialog {
        id: confirmation
        parent: root; anchors.centerIn: parent; width: 360; modal: true
        closePolicy: Popup.NoAutoClose
        standardButtons: Dialog.Yes | Dialog.No
        Label { id: confirmationMessage; width: parent.width; wrapMode: Text.WordWrap; color: "#354f75" }
        onAccepted: customGalleryService.confirmOperation(true)
        onRejected: customGalleryService.confirmOperation(false)
    }
    FileDialog {
        id: exportPicker
        objectName: "customExportDialog"
        title: "导出图库"
        fileMode: FileDialog.SaveFile
        currentFolder: customGalleryService.exportDirectoryUrl
        defaultSuffix: selectedNameFilter.index === 1 ? "xingtu-gallery" : "json"
        nameFilters: ["星图图库 (*.json)", "安卓路线包 (*.xingtu-gallery)"]
        onAccepted: customGalleryService.exportGalleryTo(selectedFile.toString())
    }
    FileDialog { id: importPicker; title: "导入自定义图集"; nameFilters: ["星图图库与路线包 (*.json *.xingtu-gallery *.zip)"]; onAccepted: customGalleryService.importGallery(selectedFile.toString()) }
}
