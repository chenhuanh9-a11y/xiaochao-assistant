# 小抄地图制作路线包（`.xingtu-route`）标准流程

本流程用于将作者提供的多楼层小抄合图（如展十版超清 JPG/PNG），自动转换为可直接导入星图客户端使用的 `.xingtu-route` 路线包。

## 前置准备

1. **对应赛季与难度的官方结构包（`.xingtu-map`）**
   - 例如：`E:\codex\deliveries\星图-S1结构包-2.105.3133558\星图-磷光症-困难-结构包-2.105.3133558.xingtu-map`
2. **作者小抄原图目录**
   - 支持嵌套子目录，工具会自动递归扫描 `.jpg` / `.jpeg` / `.png`，并自动跳过文件名包含 `教学`、`必看`、`说明`、`教程`、`目录`、`封面` 的非地图图。

## 自动化处理链路（6 步）

统一入口脚本：`tools/build_cheatsheet_route_package.py`

1. **解码官方结构包**：使用正式归档与结构解码器读取每张图各楼层的真值 `shared_mask`。
2. **三层合图自动切分**：
   - 自动定位合图中 3 个楼层主体（默认：左上 `-1`、右上 `-2`、右下 `-3`），并按最近楼层距离隔离邻层，防止串图。
3. **全局 1 对 1 结构匹配**：
   - 将每张小抄的 3 层轮廓与结构包全部地图真值做 IoU 匹配，全局最优 1 对 1 分配，避免重名或中文命名差异导致错图。
4. **亚像素仿射配准 + 结构掩膜一键剪切抠底**：
   - 按楼层执行由粗到细的 `(sx, sy, tx, ty)` 坐标上升，计算高精度 `matrixDisplayToReference`；
   - 将官方结构真值 `shared_mask` 反投影回小抄图层，直接以结构轮廓作为剪切蒙版：结构重合区全部保留，外部纯黑背景、**环状地图中间的封闭大黑块**以及地图外的灰暗水印全部清除为 `alpha = 0`；同时在墙边 60px 窄带内保留高亮文字/图标（如矿车、发令台、锅炉房、炼金室）。
5. **作者身份一致（支持直接覆盖升级老路线包）**：
   - 使用 `--author-slug`（如 `zhan10`）自动生成统一作者标识 `profileId = author-<slug>-<season>`（如 `author-zhan10-s1`）和展示名（如 `展十 · S1 噩梦` / `展十 · S1 困难`），确保后续更新包导入时**直接覆盖升级**同作者旧包，不会出现两张重复卡片。
6. **画质压缩与尺寸控制（防包体膨胀）**：
   - 默认单层最长边压缩到 `--max-dim 1024`（并同步换算仿射矩阵，不影响对齐精度）；
   - 默认 `--quantize-colors 256` 做自适应色板压缩并输出 8-bit `RGBA` PNG（`compress_level=9`），透明像素 RGB 清零；
   - 典型体积可将 70+ MB 超清原图压至 **12～15 MB**，同时保持文字、数字与路线清晰锐利。
7. **正式导出与回环校验**：
   - 调用 `tools/export_author_display_component.py` 完成格式校验、仿射校验、归档写入与 `decode_author_display` 全量回环验证，生成最终 `.xingtu-route`。

## 标准命令示例

```powershell
$py = "E:\codex project\2026-10-30\task-3\qt-integration\.venv-qt-isolated\Scripts\python.exe"

& $py tools/build_cheatsheet_route_package.py `
  --base-package "E:\codex\deliveries\星图-S1结构包-2.105.3133558\星图-磷光症-困难-结构包-2.105.3133558.xingtu-map" `
  --source-dir "D:\kuake download\困难（超清，展十版）10.14" `
  --author-slug "zhan10" `
  --author-name "展十" `
  --resource-version "2026.11.27.zhan10-10.14" `
  --output "E:\codex\deliveries\星图-S1路线包-展十\星图-磷光症-困难-展十路线包-10.14.xingtu-route" `
  --max-dim 1024 `
  --quantize-colors 256 `
  --report-dir "E:\codex\temp\zhan10-report-difficult" `
  --preview-count 3 `
  --overwrite
```

## 验收核对项

1. `mapsMatched == mapsInBase`（每张地图都有唯一匹配，无缺图、无重图）。
2. `avgAlignIou >= 0.94`，抽查 `report-dir/overlay_*.png` 确认绿色结构外框与小抄房型贴合。
3. 产物文件体积合理（通常 10～20 MB 区间）；若原图文字极细可适当调大 `--max-dim 1280`，若包体偏大可降到 `--max-dim 896`。
4. 在星图客户端「地图资源 → 导入」中导入 `.xingtu-route`，确认预览图与游戏浮层均正常显示且透明背景无黑底遮挡。
