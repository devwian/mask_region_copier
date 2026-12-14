# 化铁为金 (Mask Region Copier)

点击二值栅格 mask 中的连通区域，将其转为多边形并直接添加到目标矢量图层的编辑会话。

## 适用数据

- 单波段二值栅格：`1` 为前景，`0` 和 NoData 为背景。
- 目标图层：Polygon / MultiPolygon（支持 PolygonZ / MultiPolygonZ）。
- mask 与目标图层的 CRS 必须一致。
- “连通”按 GDAL polygonize 的四邻接规则判断；斜角接触不合并。

## 使用

1. 在 QGIS 4 中通过 ZIP 安装或手动部署并启用 **Mask Region Copier (化铁为金)**。
2. 打开插件面板，选择 mask 栅格和目标 SHP。
3. 点击“开始拾取”，然后在地图上点击前景区域（默认开启**多选模式**：连续点击多个前景区域可累加选择，再次点击已选区域可取消选择，点击空白/NoData 不清空已有选择；取消勾选“多选模式”则切换为单选，此时按住 `Ctrl`/`Shift` 点击仍可多选）。
4. 插件会矢量化并黄色高亮所有已选中的连通区域，也可点击“清空选择”一键取消。
5. 可填写 `id`；留空时保留目标图层的默认值。
6. 点击“添加到目标编辑会话 (N)”。批量添加作为一个可撤销编辑命令写入编辑缓冲，添加后仍保持拾取状态且不切换当前活动图层，可直接继续点选下一批区域。
7. **全部检查无误后，在 QGIS 图层编辑工具栏中点击“保存”**。插件不会自动提交或保存。

每次拾取会按源 mask 缓存矢量化结果。更换 mask 图层后缓存会自动清除。

## 安全行为

- 源 mask 只读，不会修改。
- 添加前会对本地 Shapefile 进行只读 `.shp`/`.shx`/`.dbf` 完整性预检，发现截断或记录数/索引不一致时直接阻止编辑。
- 目标图层未编辑时，添加前会弹窗确认是否开启编辑；若由插件开启编辑但添加失败，会自动回滚，不影响用户此前已有的编辑会话。
- 中间二值栅格在矢量化完成后自动清理，预览图层和临时矢量缓存随插件卸载清理。

## 安装

推荐方式：在 QGIS 4 中打开 **插件 → 管理并安装插件 → 从 ZIP 安装**，选择 `mask_region_copier_1.0.0.zip`。

手动方式：将整个 `mask_region_copier` 文件夹复制到 QGIS 用户配置目录的 `python/plugins/` 下（可通过 QGIS“设置 → 用户配置文件夹”定位）：

- Windows: `%APPDATA%\QGIS\QGIS4\profiles\default\python\plugins\`
- macOS: `~/Library/Application Support/QGIS/QGIS4/profiles/default/python/plugins/`
