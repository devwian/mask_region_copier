"""Click a connected foreground region in a raster and append it to a vector edit buffer."""
import gc
import os
import struct
from datetime import datetime

from qgis import processing
from qgis.core import (
    Qgis, QgsApplication, QgsCoordinateTransform, QgsCsException, QgsFeature, QgsFeatureRequest,
    QgsFillSymbol, QgsGeometry, QgsMapLayer, QgsProcessingContext, QgsProcessingException,
    QgsProject, QgsRasterLayer, QgsRectangle, QgsVectorLayer, QgsVectorLayerUtils,
    QgsWkbTypes,
)
from qgis.gui import QgsMapLayerComboBox, QgsMapToolEmitPoint
from qgis.PyQt import sip
from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtWidgets import (
    QCheckBox, QDockWidget, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QProgressBar, QPushButton, QVBoxLayout, QWidget,
)


class RegionPickTool(QgsMapToolEmitPoint):
    clicked = pyqtSignal(object, object)

    def __init__(self, canvas):
        super().__init__(canvas)
        self.setCursor(Qt.CursorShape.CrossCursor)

    def canvasReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.toMapCoordinates(event.pos()), event.modifiers())


def _shapefile_path_from_layer(layer):
    if layer is None or layer.providerType() != "ogr":
        return None
    source = layer.source().split("|")[0]
    if source.lower().endswith(".shp") and os.path.isfile(source):
        return source
    return None


def _check_shapefile_integrity(shp_path):
    """Verify SHP/SHX/DBF record counts and record framing without modifying files."""
    base, _ = os.path.splitext(shp_path)
    shx_path = base + ".shx"
    dbf_path = base + ".dbf"
    if not os.path.isfile(shx_path) or not os.path.isfile(dbf_path):
        raise QgsProcessingException(
            "目标 Shapefile 缺少配套的 .shx 或 .dbf 文件，已阻止编辑以避免损坏数据。"
        )

    try:
        with open(dbf_path, "rb") as f:
            dbf_header = f.read(8)
        if len(dbf_header) < 8:
            raise QgsProcessingException("目标 DBF 文件头不完整，已阻止编辑。")
        dbf_count = struct.unpack("<I", dbf_header[4:8])[0]

        shx_size = os.path.getsize(shx_path)
        if shx_size < 100 or (shx_size - 100) % 8 != 0:
            raise QgsProcessingException("目标 SHX 索引文件长度异常，已阻止编辑。")
        shx_records = []
        with open(shx_path, "rb") as f:
            shx_header = f.read(100)
            shx_word_len = struct.unpack(">I", shx_header[24:28])[0]
            if shx_word_len * 2 != shx_size:
                raise QgsProcessingException("目标 SHX 文件头声明长度与实际字节数不一致，已阻止编辑。")
            while True:
                rec = f.read(8)
                if not rec:
                    break
                offset_words, content_words = struct.unpack(">2I", rec)
                shx_records.append((offset_words * 2, content_words * 2))

        shp_size = os.path.getsize(shp_path)
        if shp_size < 100:
            raise QgsProcessingException("目标 SHP 文件头不完整，已阻止编辑。")
        shp_records = []
        with open(shp_path, "rb") as f:
            shp_header = f.read(100)
            shp_word_len = struct.unpack(">I", shp_header[24:28])[0]
            if shp_word_len * 2 != shp_size:
                raise QgsProcessingException(
                    "目标 SHP 文件头声明长度与实际大小不一致（可能已截断），已阻止编辑。请先恢复完整备份。"
                )
            pos = 100
            while pos < shp_size:
                rec_header = f.read(8)
                if len(rec_header) < 8:
                    raise QgsProcessingException(
                        "目标 SHP 末尾存在被截断的记录头，已阻止编辑。请先恢复完整备份。"
                    )
                _, content_words = struct.unpack(">2I", rec_header)
                content_bytes = content_words * 2
                if content_bytes <= 0 or pos + 8 + content_bytes > shp_size:
                    raise QgsProcessingException(
                        "目标 SHP 存在空记录或被截断的几何记录，已阻止编辑。请先恢复完整备份。"
                    )
                shp_records.append((pos, content_bytes))
                pos += 8 + content_bytes
                f.seek(pos)
    except QgsProcessingException:
        raise
    except OSError as exc:
        raise QgsProcessingException("无法校验目标 SHP 完整性：{}".format(exc)) from exc

    if len(shp_records) != dbf_count or len(shx_records) != len(shp_records) or shx_records != shp_records:
        raise QgsProcessingException(
            "目标 Shapefile 完整性异常（SHP={} 条，SHX={} 条，DBF={} 条，或索引偏移不一致）。"
            "请先从原始数据或备份恢复完整 SHP，再进行编辑。".format(
                len(shp_records), len(shx_records), dbf_count
            )
        )


def _remove_file_silently(path):
    if not path:
        return
    for candidate in (path, path + ".aux.xml", path + "-wal", path + "-shm"):
        try:
            if os.path.isfile(candidate):
                os.remove(candidate)
        except OSError:
            pass


class MaskRegionCopierDock(QDockWidget):
    def __init__(self, iface, parent=None):
        super().__init__("化铁为金 · Mask Region Copier", parent)
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self._cache_key = None
        self._regions = None
        self._regions_temp_path = None
        self._selected_regions = {}
        self._preview = None
        self._preview_id = None
        self._previous_tool = None
        self._busy = False
        self._closing = False
        self.setObjectName("MaskRegionCopierDock")
        self._build_ui()
        self._pick_tool = RegionPickTool(self.canvas)
        self._pick_tool.clicked.connect(self._on_clicked)
        self.canvas.mapToolSet.connect(self._on_tool_changed)
        QgsProject.instance().layersRemoved.connect(self._on_layers_removed)
        QgsProject.instance().cleared.connect(self._on_project_cleared)

    def _build_ui(self):
        root = QWidget(self)
        layout = QVBoxLayout(root)
        form = QFormLayout()
        self.mask_combo = QgsMapLayerComboBox(self)
        self.mask_combo.setFilters(Qgis.LayerFilter.RasterLayer)
        self.target_combo = QgsMapLayerComboBox(self)
        self.target_combo.setFilters(Qgis.LayerFilter.PolygonLayer)
        self.id_edit = QLineEdit()
        self.id_edit.setPlaceholderText("可选；仅写入目标图层同名字段")
        self.multi_select_check = QCheckBox("多选模式（点击累加/取消，可批量添加）")
        self.multi_select_check.setChecked(True)
        form.addRow("Mask 栅格", self.mask_combo)
        form.addRow("目标矢量图层", self.target_combo)
        form.addRow("要素 id", self.id_edit)
        layout.addLayout(form)
        layout.addWidget(self.multi_select_check)

        buttons = QHBoxLayout()
        self.pick_button = QPushButton("开始拾取")
        self.clear_button = QPushButton("清空选择")
        self.clear_button.setEnabled(False)
        self.add_button = QPushButton("添加到目标编辑会话")
        self.add_button.setEnabled(False)
        buttons.addWidget(self.pick_button)
        buttons.addWidget(self.clear_button)
        layout.addLayout(buttons)
        layout.addWidget(self.add_button)

        self.status = QLabel("请选择 mask 和目标图层。点击后按四邻接连通区域提取，支持多选批量添加。")
        self.status.setWordWrap(True)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        layout.addWidget(self.status)
        layout.addWidget(self.progress)
        layout.addStretch()
        self.setWidget(root)
        self.pick_button.clicked.connect(self.toggle_picking)
        self.clear_button.clicked.connect(self._on_clear_clicked)
        self.add_button.clicked.connect(self.add_selected_to_target)
        self.mask_combo.layerChanged.connect(self._clear_cache)
        self.target_combo.layerChanged.connect(self._on_target_changed)

    def _layers(self):
        mask = self.mask_combo.currentLayer()
        target = self.target_combo.currentLayer()
        return mask if isinstance(mask, QgsRasterLayer) else None, target if isinstance(target, QgsVectorLayer) else None

    def _update_selection_buttons(self):
        count = len(self._selected_regions)
        has_sel = count > 0
        if hasattr(self, "add_button"):
            self.add_button.setEnabled(not self._busy and has_sel)
            self.add_button.setText(
                "添加到目标编辑会话 ({})".format(count) if has_sel else "添加到目标编辑会话"
            )
        if hasattr(self, "clear_button"):
            self.clear_button.setEnabled(not self._busy and has_sel)

    def _set_busy(self, busy):
        self._busy = busy
        self.progress.setVisible(busy)
        self.pick_button.setEnabled(not busy)
        self._update_selection_buttons()
        self.canvas.setRenderFlag(True)

    def _clear_cache(self, *_):
        if self._busy:
            return
        self._cache_key = None
        self._regions = None
        temp_path = self._regions_temp_path
        self._regions_temp_path = None
        gc.collect()
        _remove_file_silently(temp_path)
        self._clear_selection()
        if not self._closing:
            self._set_status("图层已改变，缓存已清除。")

    def _on_project_cleared(self):
        self._preview = None
        self._preview_id = None
        self.target_combo.setExceptedLayerList([])
        self._clear_cache()

    def _on_layers_removed(self, layer_ids):
        if self._preview_id is not None and self._preview_id in layer_ids:
            self._preview = None
            self._preview_id = None
            self.target_combo.setExceptedLayerList([])
            self._selected_regions.clear()
            self._update_selection_buttons()
        if self._cache_key and self._cache_key[0] in layer_ids:
            self._clear_cache()

    def _on_clear_clicked(self):
        if self._busy:
            return
        self._clear_selection()
        self._set_status("已清空当前选中的区域。")

    def _on_target_changed(self, *_):
        self._update_selection_buttons()
        self._set_status("目标图层已改变。")

    def _set_status(self, text, warning=False):
        self.status.setText(text)
        self.status.setStyleSheet("color:#b00020;" if warning else "")

    def toggle_picking(self):
        if self.canvas.mapTool() is self._pick_tool:
            self.stop_picking()
            return
        mask, target = self._layers()
        if not mask or not target:
            self._show_error("请先选择 mask 栅格和目标多边形图层。")
            return
        try:
            self._validate_layers(mask, target)
        except Exception as exc:
            self._show_error(str(exc))
            return
        self._previous_tool = self.canvas.mapTool()
        self.canvas.setMapTool(self._pick_tool)
        self.pick_button.setText("停止拾取")
        self._set_status("请在地图上点击 mask 中的前景区域。")

    def stop_picking(self):
        if self.canvas.mapTool() is self._pick_tool:
            prev = self._previous_tool
            if prev is not None and prev is not self._pick_tool and not sip.isdeleted(prev):
                self.canvas.setMapTool(prev)
            elif self.iface.actionPan() is not None:
                self.iface.actionPan().trigger()
            else:
                self.canvas.unsetMapTool(self._pick_tool)
        self._previous_tool = None
        self.pick_button.setText("开始拾取")

    def _on_tool_changed(self, new_tool, _old_tool=None):
        if new_tool is not self._pick_tool:
            self.pick_button.setText("开始拾取")
            self._previous_tool = None

    def _validate_layers(self, mask, target):
        if not mask or not mask.isValid() or mask.dataProvider() is None:
            raise QgsProcessingException("mask 图层无效。")
        if mask.dataProvider().bandCount() != 1:
            raise QgsProcessingException("当前只支持单波段二值 mask。")
        if not target or not target.isValid() or target.dataProvider() is None:
            raise QgsProcessingException("目标矢量图层无效。")
        if target.geometryType() != Qgis.GeometryType.Polygon:
            raise QgsProcessingException("目标图层必须是 Polygon 或 MultiPolygon。")
        if mask.crs() != target.crs():
            raise QgsProcessingException(
                "mask 与目标图层坐标系不同（{} vs {}）。为避免复制位置偏移，请先重投影目标图层或 mask。".format(
                    mask.crs().authid(), target.crs().authid()))
        caps = target.dataProvider().capabilities()
        if not (caps & Qgis.VectorProviderCapability.AddFeatures):
            raise QgsProcessingException("目标图层数据源不支持新增要素。")

    def _ensure_regions(self, mask):
        key = (mask.id(), mask.source())
        if self._cache_key == key and self._regions is not None:
            return
        self._clear_cache()
        self._cache_key = key
        self._set_status("正在矢量化 mask（首次点击可能需要一些时间）……")
        QgsApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        binary_path = None
        try:
            calculator = QgsApplication.processingRegistry().algorithmById("gdal:rastercalculator")
            polygonize = QgsApplication.processingRegistry().algorithmById("gdal:polygonize")
            if calculator is None or polygonize is None:
                raise QgsProcessingException("未找到 GDAL Processing 算法。请确认 QGIS 已安装 GDAL 提供程序。")
            context = QgsProcessingContext()
            context.setProject(QgsProject.instance())
            calc_result = processing.run(
                "gdal:rastercalculator",
                {
                    "INPUT_A": mask,
                    "BAND_A": 1,
                    "FORMULA": "A == 1",
                    "NO_DATA": 0,
                    "RTYPE": 0,  # Byte (uint8)
                    "CREATION_OPTIONS": "COMPRESS=DEFLATE",
                    "OUTPUT": "TEMPORARY_OUTPUT",
                },
                context=context,
            )
            calc_out = calc_result.get("OUTPUT")
            if isinstance(calc_out, QgsMapLayer):
                binary_path = calc_out.source()
                calc_out = None
            elif isinstance(calc_out, str):
                taken_bin = context.takeResultLayer(calc_out)
                if taken_bin is not None:
                    binary_path = taken_bin.source()
                    taken_bin = None
                else:
                    binary_path = calc_out
            if not binary_path or not os.path.isfile(binary_path):
                raise QgsProcessingException("二值化失败：未生成临时二值栅格。")

            poly_result = processing.run(
                "gdal:polygonize",
                {
                    "INPUT": binary_path,
                    "BAND": 1,
                    "FIELD": "DN",
                    "EIGHT_CONNECTEDNESS": False,
                    "OUTPUT": "TEMPORARY_OUTPUT",
                },
                context=context,
            )
            poly_out = poly_result.get("OUTPUT")
            regions = None
            if isinstance(poly_out, QgsVectorLayer):
                regions = poly_out
                self._regions_temp_path = poly_out.source().split("|")[0]
            elif isinstance(poly_out, str):
                regions = context.takeResultLayer(poly_out)
                if regions is None:
                    regions = QgsVectorLayer(poly_out, "Mask 连通区域（缓存）", "ogr")
                self._regions_temp_path = poly_out.split("|")[0]
            if regions is None or not regions.isValid():
                raise QgsProcessingException("mask 矢量化失败。")
            regions.setName("Mask 连通区域（缓存）")
            regions.dataProvider().createSpatialIndex()
            self._regions = regions
            count = regions.featureCount()
            if count == 0:
                self._set_status("矢量化完成：未检测到值为 1 的前景区域。", warning=True)
            else:
                self._set_status("矢量化完成：{} 个前景多边形。请点击要复制的区域。".format(count))
        except Exception as exc:
            self._cache_key = None
            self._regions = None
            raise QgsProcessingException(str(exc)) from exc
        finally:
            gc.collect()
            _remove_file_silently(binary_path)
            QgsApplication.restoreOverrideCursor()

    def _on_clicked(self, point, modifiers=Qt.KeyboardModifier.NoModifier):
        if self._busy or self._closing:
            return
        mask, target = self._layers()
        try:
            self._validate_layers(mask, target)
            self._set_busy(True)
            self._ensure_regions(mask)
            multi = self.multi_select_check.isChecked() or bool(
                modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
            )
            self._select_at(point, multi=multi)
        except Exception as exc:
            self._show_error(str(exc))
        finally:
            self._set_busy(False)

    def _selection_summary(self):
        total_area = sum(g.area() for g in self._selected_regions.values())
        total_parts = sum(
            len(g.asMultiPolygon()) if g.isMultipart() else 1
            for g in self._selected_regions.values()
        )
        return len(self._selected_regions), total_area, total_parts

    def _select_at(self, point, multi=False):
        if self._regions is None:
            return
        project = QgsProject.instance()
        canvas_crs = self.canvas.mapSettings().destinationCrs()
        point_geom = QgsGeometry.fromPointXY(point)
        if canvas_crs.isValid() and canvas_crs != self._regions.crs():
            try:
                res = point_geom.transform(QgsCoordinateTransform(canvas_crs, self._regions.crs(), project))
                if res != Qgis.GeometryOperationResult.Success:
                    raise QgsProcessingException("点击坐标转换失败。")
            except QgsCsException as exc:
                raise QgsProcessingException("点击坐标转换失败：{}".format(exc)) from exc
        p = point_geom.asPoint()
        search_rect = QgsRectangle(p.x() - 1e-5, p.y() - 1e-5, p.x() + 1e-5, p.y() + 1e-5)
        hits = list(self._regions.getFeatures(QgsFeatureRequest().setFilterRect(search_rect)))
        candidates = []
        for feature in hits:
            geom = feature.geometry()
            if geom is None or geom.isEmpty():
                continue
            try:
                contains = geom.contains(point_geom)
            except Exception:
                contains = False
            if contains:
                candidates.append((geom.area(), feature.id(), feature))
        if not candidates:
            for feature in hits:
                geom = feature.geometry()
                if geom is not None and not geom.isEmpty() and geom.intersects(point_geom):
                    candidates.append((geom.area(), feature.id(), feature))
        if not candidates:
            if multi and self._selected_regions:
                count, total_area, _ = self._selection_summary()
                self._set_status(
                    "点击位置没有前景区域，已保留当前选中的 {} 个区域（总面积 {:.1f} m²）。".format(
                        count, total_area
                    ),
                    warning=True,
                )
            else:
                self._clear_selection()
                self._set_status("点击位置没有前景区域，或点击在了 NoData 上。", warning=True)
            return

        _, fid, feature = min(candidates, key=lambda item: item[0])
        geom = QgsGeometry(feature.geometry())
        toggled_off = False
        if multi:
            if fid in self._selected_regions:
                del self._selected_regions[fid]
                toggled_off = True
            else:
                self._selected_regions[fid] = geom
        else:
            self._selected_regions = {fid: geom}

        if not self._selected_regions:
            self._remove_preview_layer()
            self._update_selection_buttons()
            self.canvas.refresh()
            self._set_status("已取消选择，当前无选中区域。")
            return

        self._show_preview()
        self._update_selection_buttons()
        count, total_area, total_parts = self._selection_summary()
        if toggled_off:
            self._set_status(
                "已取消该区域，当前仍选中 {} 个区域（总面积 {:.1f} m²，{} 个多边形部分）。".format(
                    count, total_area, total_parts
                )
            )
        elif multi:
            self._set_status(
                "已选中 {} 个区域：总面积 {:.1f} m²，{} 个多边形部分。再次点击已选区域可取消选择。".format(
                    count, total_area, total_parts
                )
            )
        else:
            self._set_status(
                "已选中区域：{:.1f} m²，{} 个多边形部分。确认后添加到目标编辑会话。".format(
                    total_area, total_parts
                )
            )

    def _restore_active_layer(self, layer):
        if layer is None or sip.isdeleted(layer):
            return
        if layer.id() == self._preview_id:
            return
        if QgsProject.instance().mapLayer(layer.id()) is not None and self.iface.activeLayer() is not layer:
            self.iface.setActiveLayer(layer)

    def _remove_preview_layer(self):
        prev_active = self.iface.activeLayer()
        preview_id = self._preview_id
        prev_active_id = (
            prev_active.id()
            if prev_active is not None and not sip.isdeleted(prev_active)
            else None
        )
        self._preview = None
        self._preview_id = None
        self.target_combo.setExceptedLayerList([])
        if preview_id is not None:
            project = QgsProject.instance()
            if project.mapLayer(preview_id) is not None:
                project.removeMapLayer(preview_id)
        if prev_active_id is not None and prev_active_id != preview_id:
            self._restore_active_layer(prev_active)

    def _show_preview(self):
        project = QgsProject.instance()
        preview_features = []
        for geom in self._selected_regions.values():
            pf = QgsFeature()
            pf.setGeometry(geom)
            preview_features.append(pf)

        existing = project.mapLayer(self._preview_id) if self._preview_id is not None else None
        if isinstance(existing, QgsVectorLayer) and existing.isValid() and existing.crs() == self._regions.crs():
            dp = existing.dataProvider()
            old_ids = list(existing.allFeatureIds())
            if old_ids:
                dp.deleteFeatures(old_ids)
            if preview_features:
                dp.addFeatures(preview_features)
            existing.updateExtents()
            existing.triggerRepaint()
            self.canvas.refresh()
            return

        prev_active = self.iface.activeLayer()
        if prev_active is not None and not sip.isdeleted(prev_active) and prev_active.id() == self._preview_id:
            prev_active = None
        self._remove_preview_layer()
        preview = QgsVectorLayer("Polygon?crs=" + self._regions.crs().authid(), "选中区域预览", "memory")
        if not preview.isValid():
            raise QgsProcessingException("无法创建预览图层。")
        if preview_features:
            preview.dataProvider().addFeatures(preview_features)
        symbol = QgsFillSymbol.createSimple({"color": "255,210,0,90", "outline_color": "220,120,0", "outline_width": 1.5})
        preview.renderer().setSymbol(symbol)
        preview.setCustomProperty("mask_region_copier_preview", True)
        project.addMapLayer(preview, False)
        self._preview = preview
        self._preview_id = preview.id()
        self.target_combo.setExceptedLayerList([preview])
        root = project.layerTreeRoot()
        mask, _ = self._layers()
        mask_node = root.findLayer(mask.id()) if mask else None
        if mask_node is not None and mask_node.parent() is not None:
            parent = mask_node.parent()
            parent.insertLayer(parent.children().index(mask_node), preview)
        else:
            root.insertLayer(0, preview)
        self._restore_active_layer(prev_active)
        preview.triggerRepaint()
        self.canvas.refresh()

    def _clear_selection(self):
        self._selected_regions.clear()
        self._remove_preview_layer()
        self._update_selection_buttons()
        self.canvas.refresh()

    @staticmethod
    def _extract_polygons(geom):
        if geom.isNull() or geom.isEmpty():
            return []
        if geom.type() != Qgis.GeometryType.Polygon:
            parts = []
            for part in geom.asGeometryCollection():
                if part.type() == Qgis.GeometryType.Polygon:
                    if part.isMultipart():
                        parts.extend(p for p in part.asMultiPolygon() if p)
                    else:
                        poly = part.asPolygon()
                        if poly:
                            parts.append(poly)
            return parts
        if geom.isMultipart():
            return [p for p in geom.asMultiPolygon() if p]
        poly = geom.asPolygon()
        return [poly] if poly else []

    def _target_feature(self, mask, target, selected_id, selected_geom):
        geom = QgsGeometry(selected_geom)
        if not geom.isGeosValid():
            geom = geom.makeValid()
        polygons = self._extract_polygons(geom)
        if not polygons:
            raise QgsProcessingException("选中区域的几何为空或不是多边形。")
        geom = QgsGeometry.fromMultiPolygonXY(polygons) if len(polygons) > 1 else QgsGeometry.fromPolygonXY(polygons[0])
        if QgsWkbTypes.isMultiType(target.wkbType()) and not geom.isMultipart():
            geom.convertToMultiType()
        if QgsWkbTypes.hasZ(target.wkbType()):
            geom.get().addZValue(0.0)

        attrs = {}
        entered_id = self.id_edit.text().strip()
        for i, field in enumerate(target.fields()):
            name = field.name()
            if name == "id" and entered_id:
                try:
                    attrs[i] = field.convertCompatible(entered_id)
                except ValueError as exc:
                    raise QgsProcessingException("要素 id 格式与目标字段类型不兼容：{}".format(exc)) from exc
            elif name == "source_mask":
                value = mask.name()
            elif name == "source_fid":
                value = selected_id
            elif name == "source_date":
                value = datetime.now().strftime("%Y-%m-%d")
            else:
                continue
            if name != "id":
                try:
                    attrs[i] = field.convertCompatible(value)
                except ValueError:
                    continue

        return QgsVectorLayerUtils.createFeature(target, geom, attrs)

    def add_selected_to_target(self):
        if not self._selected_regions or self._busy:
            return
        mask, target = self._layers()
        try:
            self._validate_layers(mask, target)
            shp_path = _shapefile_path_from_layer(target)
            if shp_path:
                _check_shapefile_integrity(shp_path)
        except Exception as exc:
            self._show_error(str(exc))
            return

        was_picking = self.canvas.mapTool() is self._pick_tool
        prev_active = self.iface.activeLayer()
        if prev_active is not None and not sip.isdeleted(prev_active) and prev_active.id() == self._preview_id:
            prev_active = None

        count, total_area, _ = self._selection_summary()
        started_editing = False
        if not target.isEditable():
            reply = QMessageBox.question(
                self, "开启目标图层编辑",
                "目标图层当前未编辑。是否开启编辑，并把选中的 {} 个区域添加到编辑会话？\n\n"
                "只有稍后在 QGIS 中点击“保存”，才会写回原 SHP。".format(count),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if reply != QMessageBox.StandardButton.Yes:
                return
            if not target.startEditing():
                self._show_error("无法开启目标图层编辑。请检查数据源权限和字段状态。")
                return
            started_editing = True

        edit_command_started = False
        try:
            features = [
                self._target_feature(mask, target, fid, geom)
                for fid, geom in self._selected_regions.items()
            ]
            target.beginEditCommand("化铁为金: 添加 {} 个区域".format(len(features)))
            edit_command_started = True
            for feature in features:
                if not target.addFeature(feature):
                    raise QgsProcessingException("添加要素失败。请检查目标图层是否可编辑以及字段约束。")
            target.endEditCommand()
            edit_command_started = False
            target.triggerRepaint()
            self._clear_selection()
            self._restore_active_layer(prev_active)
            if was_picking and self.canvas.mapTool() is not self._pick_tool:
                self.canvas.setMapTool(self._pick_tool)
                self.pick_button.setText("停止拾取")
            self.canvas.refresh()
            self._set_status(
                "已添加 {} 个区域到目标图层的编辑会话（总面积 {:.1f} m²）。可继续点选下一个区域，完成后在 QGIS 中点击“保存”。".format(
                    len(features), total_area
                )
            )
        except Exception as exc:
            if edit_command_started:
                target.destroyEditCommand()
            if started_editing:
                target.rollBack()
            self._restore_active_layer(prev_active)
            self._show_error(str(exc))

    def _show_error(self, message):
        self._set_status(message, warning=True)
        self.iface.messageBar().pushMessage("化铁为金", message, level=Qgis.MessageLevel.Critical, duration=8)

    def cleanup(self):
        self._closing = True
        self.stop_picking()
        try:
            self.canvas.mapToolSet.disconnect(self._on_tool_changed)
        except (TypeError, RuntimeError):
            pass
        try:
            QgsProject.instance().layersRemoved.disconnect(self._on_layers_removed)
        except (TypeError, RuntimeError):
            pass
        try:
            QgsProject.instance().cleared.disconnect(self._on_project_cleared)
        except (TypeError, RuntimeError):
            pass
        self._clear_cache()
        if self._pick_tool is not None:
            self._pick_tool.deleteLater()
            self._pick_tool = None

    def closeEvent(self, event):
        self.stop_picking()
        self._clear_selection()
        super().closeEvent(event)


class MaskRegionCopierPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.dock = None
        self.action = None

    def initGui(self):
        from qgis.PyQt.QtGui import QAction, QIcon
        self.action = QAction("化铁为金 (Mask Region Copier)", self.iface.mainWindow())
        self.action.setIcon(QIcon(os.path.join(os.path.dirname(__file__), "icon.svg")))
        self.action.triggered.connect(self.show)
        self.iface.addPluginToMenu("&化铁为金 (Mask Region Copier)", self.action)
        self.iface.addPluginToRasterMenu("&化铁为金 (Mask Region Copier)", self.action)
        self.iface.addToolBarIcon(self.action)

    def show(self):
        if self.dock is None:
            self.dock = MaskRegionCopierDock(self.iface, self.iface.mainWindow())
            self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)
        self.dock.show()
        self.dock.raise_()

    def unload(self):
        if self.dock is not None:
            self.dock.cleanup()
            self.dock.close()
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
        if self.action is not None:
            self.iface.removePluginMenu("&化铁为金 (Mask Region Copier)", self.action)
            self.iface.removePluginRasterMenu("&化铁为金 (Mask Region Copier)", self.action)
            self.iface.removeToolBarIcon(self.action)
            self.action.deleteLater()
            self.action = None
