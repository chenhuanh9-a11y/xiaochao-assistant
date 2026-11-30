pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Dialogs
import QtQuick.Layouts

Item {
    id: root
    implicitWidth: 1000
    implicitHeight: 680
    property bool embedded: false
    readonly property var state: customGalleryService.snapshot
    readonly property bool editing: state.editing || false
    readonly property bool showPointNumbers: settingsService && settingsService.persistedValues.routePointNumbers || false
    property real savedMapsScrollY: 0
    property real savedPointsScrollY: 0
    property int prevPointCount: 0
    property string prevMapId: ""
    property string prevGalleryKey: ""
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
    function askName(operation, initial) {
        nameDialog.operation = operation
        nameField.text = initial
        nameDialog.open()
        nameField.forceActiveFocus()
    }
    Connections {
        target: customGalleryService
        function onChanged() {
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
                ToolTip.text: root.state.readonly ? "默认图库只读，复制后可开启底图描边" : "在原版底图上叠加房间与走道描边（保留全部图标，并同步到游戏浮层）"
                onActivated: customGalleryService.setTheme(currentValue)
            }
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
                    anchors.fill: parent; anchors.margins: 16; spacing: 10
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
                    GridView {
                        id: maps
                        objectName: "customMapGrid"
                        Layout.fillWidth: true; Layout.fillHeight: true
                        clip: true; model: root.state.maps
                        cellWidth: Math.max(152, Math.floor(width / Math.max(1, Math.floor(width / 152))))
                        cellHeight: 184; cacheBuffer: 368
                        ScrollBar.vertical: ScrollBar {}
                        delegate: Button {
                            id: tile
                            objectName: "customMapCard_" + modelData.id
                            required property var modelData
                            width: maps.cellWidth - 8; height: maps.cellHeight - 8
                            focusPolicy: Qt.StrongFocus; hoverEnabled: true
                            Accessible.name: modelData.name + (modelData.drawn ? "，已绘制" : "，未绘制")
                            enabled: !root.state.busy && !root.state.pendingKind
                            background: Rectangle { radius: 8; color: tile.down ? "#dce8ff" : tile.hovered ? "#e7effc" : "#f3f6fc"; border.color: tile.activeFocus ? "#2f66eb" : "#d6e0ef"; border.width: tile.activeFocus ? 2 : 1 }
                            contentItem: Column {
                                spacing: 4
                                Image { width: 132; height: 132; anchors.horizontalCenter: parent.horizontalCenter; source: tile.modelData.thumbnailUrl; asynchronous: true; cache: true; fillMode: Image.PreserveAspectFit; sourceSize.width: 264; sourceSize.height: 264 }
                                Text { width: parent.width; text: tile.modelData.name; color: "#142b4b"; font.pixelSize: 12; horizontalAlignment: Text.AlignHCenter; elide: Text.ElideRight }
                                Text { width: parent.width; text: tile.modelData.thumbnailError ? "资源待检查" : tile.modelData.drawn ? "已绘制" : "未绘制"; color: tile.modelData.drawn ? "#17775a" : "#526785"; font.pixelSize: 11; horizontalAlignment: Text.AlignHCenter }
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
                    anchors.fill: parent; anchors.margins: 12; spacing: 10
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
                id: mapArea
                Layout.fillWidth: true; Layout.fillHeight: true
                Layout.preferredWidth: 720; Layout.minimumWidth: 200
                radius: 12; color: "#e8eff9"; clip: true
                Image {
                    id: art
                    objectName: "customMapImage"
                    anchors.fill: parent; anchors.margins: 12
                    source: root.state.imageUrl || ""
                    asynchronous: true; cache: true; fillMode: Image.PreserveAspectFit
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
                                (mouse.y-oy)*root.state.imageHeight/art.paintedHeight)
                        }
                    }
                }
                Label { anchors.centerIn: parent; width: parent.width-40; horizontalAlignment: Text.AlignHCenter; wrapMode: Text.WordWrap; color: "#526785"; visible: !root.state.imageUrl; text: root.state.libraryMessage || "请选择一张地图" }
            }
                }
            }
            Rectangle {
                Layout.preferredWidth: root.width < 1000 ? 200 : 230; Layout.minimumWidth: 190; Layout.maximumWidth: 230
                Layout.fillHeight: true; color: "white"; radius: 16; border.width: 1; border.color: "#e3e9f3"
                ColumnLayout {
                    anchors.fill: parent; anchors.margins: 12; spacing: 8
                    Label { text: "目标顺序"; color: "#183a73"; font.pixelSize: 15; font.bold: true }
                    Label { text: "点房间选择目标，点走廊添加必经点。"; color: "#526785"; wrapMode: Text.WordWrap; Layout.fillWidth: true }
                    ListView {
                        id: points
                        objectName: "customPointList"
                        Layout.fillWidth: true; Layout.fillHeight: true; clip: true
                        model: root.state.points; spacing: 8
                        ScrollBar.vertical: ScrollBar {}
                        delegate: ColumnLayout {
                            required property int index
                            required property var modelData
                            width: points.width; spacing: 4
                            Label { text: root.pointCaption(parent.index, parent.modelData); color: "#354f75"; Layout.fillWidth: true; elide: Text.ElideRight }
                            RowLayout {
                                AppButton { variant: "outline"; text: "上移"; implicitWidth: 48; implicitHeight: 28; enabled: parent.parent.index>0 && !root.state.readonly && !root.state.busy; onClicked: { root.savedPointsScrollY = points.contentY; customGalleryService.movePoint(parent.parent.index,-1) } }
                                AppButton { variant: "outline"; text: "下移"; implicitWidth: 48; implicitHeight: 28; enabled: parent.parent.index<root.state.points.length-1 && !root.state.readonly && !root.state.busy; onClicked: { root.savedPointsScrollY = points.contentY; customGalleryService.movePoint(parent.parent.index,1) } }
                                AppButton { variant: "danger"; text: "移除"; implicitWidth: 48; implicitHeight: 28; enabled: !root.state.readonly && !root.state.busy; onClicked: { root.savedPointsScrollY = points.contentY; customGalleryService.removePoint(parent.parent.index) } }
                            }
                            RowLayout {
                                visible: !!root.state.supportsTrueRooms && !root.state.readonly && parent.modelData.kind === "room"
                                spacing: 4
                                Label { text: "框色"; color: "#526785"; font.pixelSize: 11 }
                                Repeater {
                                    model: (root.state.highlightColors || []).filter(function(item) { return !!item.value })
                                    delegate: Button {
                                        id: hlBtn
                                        required property var modelData
                                        readonly property int pointIndex: parent.parent.index
                                        readonly property bool activeColor: (parent.parent.modelData.highlight || "") === modelData.value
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
                    RowLayout {
                        AppButton { variant: "outline"; text: "撤销"; Layout.fillWidth: true; implicitWidth: 70; enabled: root.state.canUndo && !root.state.busy; onClicked: customGalleryService.undo() }
                        AppButton { variant: "outline"; text: "重做"; Layout.fillWidth: true; implicitWidth: 70; enabled: root.state.canRedo && !root.state.busy; onClicked: customGalleryService.redo() }
                    }
                    AppButton { variant: "danger"; text: "清空路线"; Layout.fillWidth: true; enabled: root.state.points.length>0 && !root.state.readonly && !root.state.busy; onClicked: customGalleryService.requestClearRoute() }
                    Label { visible: root.state.readonly; text: "默认图库只读，复制后即可绘制。"; color: "#526785"; wrapMode: Text.WordWrap; Layout.fillWidth: true }
                    AppButton { visible: root.state.readonly; text: "复制后编辑"; Layout.fillWidth: true; enabled: !root.state.busy && !root.state.dataError; onClicked: root.askName("copy", (root.state.galleryName || "路线") + "副本") }
                }
            }
        }
        Label { text: root.state.busy ? "正在保存或规划…" : (root.state.message || root.state.planError || (root.state.readonly ? "默认图库只读，可复制后编辑" : "路线修改后自动保存")); wrapMode: Text.WordWrap; Layout.fillWidth: true; color: root.state.planError ? "#a34837" : "#526785" }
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
