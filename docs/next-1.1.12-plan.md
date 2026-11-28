# 星图 v1.1.12 开发计划

承接 `v1.1.11` 收官约定，供新对话框直接接手开工。

## 本轮核心目标（3 项）

1. **通用候选池筛图器接入结构包门位信息**
   - 现状：4 模式 `.xingtu-map` 结构包均已内置门位数据（S0 噩梦/困难含 `side-door-anchors.json` 与 `entry-passports.json`；S1 噩梦/困难含 `entry-passports.json` 与 `s1_entrance_coordinate_index.json`），但 `app/universal_structure_eliminator.py` 目前只比对墙体与已探索空白区域，未利用门图标排除“只差侧门图标的相似图”。
   - 做法：在通用筛图器中增加可选门位辅助排除——结构包提供门位数据且当前帧清晰检测到门图标时，校验门图标在候选图上的落点与朝向，不匹配则排除；未检测到门图标或未来新赛季未配门位时，自动回退纯墙体判断。后续可顺势评估将老识别路径（S0 噩梦）逐步收拢统一。

2. **基于游戏真实房间轮廓重做「房间高亮」与「底图配色」**
   - 现状：`v1.1.11` 暂时隐藏了半成品的 `底图配色` 与 `框色` UI（后端字段保留兼容）。
   - 数据来源：游戏原始地图数据 `E:\codex\deliveries\星图-S1地图资料-2.105.3133558\source\map-configs.json`（含 `layouts[mid]['room_data']`、`roomDefinitions[rid]` 的 `room_voxels` / `room_paths` / `room_type` / `annotation`）。
   - 做法：先评估将真实房间轮廓打包/导出到结构包或客户端通用读取的方案，确保能准确拿到房间多边形轮廓后再恢复并做好「房间高亮」与「底图配色」（严格遵循《星图开发规范》，不做靠猜的半成品）。

3. **跟进路线广场联网上传/下载实机反馈**
   - `v1.1.11` 已修复下载后坐标解码与可行走格吸附；如实机联网上传/下载测出新问题，在本轮一并修掉。

## 配套参考
- 开发规范：[dev-standards.md](dev-standards.md)（已自动加载于 [AGENTS.md](../AGENTS.md)）
- 统一测试资源目录：`E:\codex\deliveries\星图-测试资源汇总\`（含 4 模式渲染底图结构包 + S0/S1 作者路线包）
