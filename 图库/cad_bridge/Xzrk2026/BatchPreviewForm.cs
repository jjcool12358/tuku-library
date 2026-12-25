using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Windows.Forms;
using Autodesk.AutoCAD.ApplicationServices;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.EditorInput;
using Autodesk.AutoCAD.Geometry;
using Autodesk.AutoCAD.GraphicsInterface;
using AcadApp = Autodesk.AutoCAD.ApplicationServices.Application;
using Polyline = Autodesk.AutoCAD.DatabaseServices.Polyline;
// 消除 System.Windows.Forms.FlowDirection 与 Autodesk.AutoCAD.DatabaseServices.FlowDirection 的命名冲突 (CS0104)
using FlowDirection = System.Windows.Forms.FlowDirection;

namespace MyToolBox
{
    public class BatchPreviewForm : Form
    {
        // 中心编号自适应字高计算：短边的 45%，最小 600mm
        public static double CalculateCenterLabelHeight(double boxWidth, double boxHeight)
        {
            double minSide = Math.Min(boxWidth, boxHeight);
            return Math.Max(600.0, minSide * 0.45);
        }

        private readonly Document _doc;
        private readonly ObjectId[] _candidateIds;
        private readonly ObjectId _targetSpaceId;
        private readonly string _inboxDir;
        private readonly string _sourceDwgName;
        private readonly ObjectId _songTiStyleId;
        private readonly Action _onClosedCallback;

        private List<DetailItem> _items;
        private double _currentTol;
        private int _activeIndex = -1;
        private bool _isBinding = false;
        private bool _isInternalUpdating = false;
        private double _lastReclusterTol;

        private DataGridView _grid;
        private NumericUpDown _numTol;
        private Label _lblSummary;

        public BatchPreviewForm(
            Document doc,
            ObjectId[] candidateIds,
            List<DetailItem> initialItems,
            double initialTol,
            string inboxDir,
            ObjectId songTiStyleId,
            Action onClosedCallback = null)
        {
            _doc = doc;
            _candidateIds = candidateIds;
            _targetSpaceId = ResolveTargetSpaceId(doc.Database, candidateIds);
            _items = initialItems;
            _currentTol = initialTol;
            _lastReclusterTol = initialTol;
            _inboxDir = inboxDir;
            _sourceDwgName = Path.GetFileName(doc.Name);
            _songTiStyleId = songTiStyleId;
            _onClosedCallback = onClosedCallback;

            InitializeUI();

            RebuildPreviewEntitiesOnCanvas();
            BindGridData(_items.Count > 0 ? _items[0].Index : -1);

            _doc.Database.ObjectModified += OnDatabaseObjectModified;
        }

        // 获取选中图元实际所在的块表记录空间（例如在布局视口中框选模型空间图元时，确保范围框绘制在模型空间而非图纸空间）
        private static ObjectId ResolveTargetSpaceId(Database db, ObjectId[] ids)
        {
            if (ids != null && ids.Length > 0)
            {
                using (Transaction tr = db.TransactionManager.StartTransaction())
                {
                    foreach (ObjectId id in ids)
                    {
                        if (id.IsValid && !id.IsErased && tr.GetObject(id, OpenMode.ForRead) is Entity ent && ent.BlockId.IsValid)
                        {
                            ObjectId ownerSpace = ent.BlockId;
                            tr.Commit();
                            return ownerSpace;
                        }
                    }
                    tr.Commit();
                }
            }
            return SymbolUtilityServices.GetBlockModelSpaceId(db);
        }

        private void InitializeUI()
        {
            Text = "大样批量识别与入库确认（可直接点击图面范围框拖动夹点，调完点【重新识别】）";
            AutoScaleMode = AutoScaleMode.Dpi;
            Size = new Size(820, 520);
            MinimumSize = new Size(680, 400);
            StartPosition = FormStartPosition.Manual;
            Rectangle workArea = Screen.PrimaryScreen.WorkingArea;
            Location = new Point(Math.Max(20, workArea.Right - Width - 30), Math.Max(40, (workArea.Height - Height) / 2));
            FormBorderStyle = FormBorderStyle.Sizable;
            ShowInTaskbar = false;

            FlowLayoutPanel topPanel = new FlowLayoutPanel
            {
                Dock = DockStyle.Top,
                Height = 46,
                FlowDirection = FlowDirection.LeftToRight,
                WrapContents = false,
                Padding = new Padding(10, 8, 10, 6)
            };

            Label lblTol = new Label
            {
                Text = "聚类间距(mm):",
                AutoSize = true,
                Margin = new Padding(0, 6, 4, 0)
            };
            _numTol = new NumericUpDown
            {
                Minimum = 0,
                Maximum = 20000,
                Increment = 100,
                DecimalPlaces = 0,
                Value = (decimal)_currentTol,
                Width = 85,
                Margin = new Padding(0, 2, 8, 0)
            };
            Button btnRecluster = new Button
            {
                Text = "重新识别",
                AutoSize = true,
                BackColor = Color.FromArgb(255, 243, 205),
                FlatStyle = FlatStyle.Flat,
                Padding = new Padding(8, 2, 8, 2),
                Margin = new Padding(0, 1, 12, 0)
            };
            btnRecluster.Click += (s, e) => OnReclusterOrSyncBoxesClicked();

            _lblSummary = new Label
            {
                AutoSize = true,
                ForeColor = Color.DarkBlue,
                Margin = new Padding(0, 6, 0, 0)
            };
            topPanel.Controls.AddRange(new Control[] { lblTol, _numTol, btnRecluster, _lblSummary });

            _grid = new DataGridView
            {
                Dock = DockStyle.Fill,
                AllowUserToAddRows = false,
                AllowUserToDeleteRows = false,
                RowHeadersVisible = false,
                SelectionMode = DataGridViewSelectionMode.FullRowSelect,
                MultiSelect = false,
                BackgroundColor = Color.White,
                AutoSizeColumnsMode = DataGridViewAutoSizeColumnsMode.Fill,
                EditMode = DataGridViewEditMode.EditOnKeystrokeOrF2 // 修复 CS0117：使用合法枚举值并配合 CellDoubleClick
            };

            DataGridViewCheckBoxColumn colCheck = new DataGridViewCheckBoxColumn
            {
                Name = "Check",
                HeaderText = "入库",
                FillWeight = 10,
                TrueValue = true,
                FalseValue = false
            };
            DataGridViewTextBoxColumn colIdx = new DataGridViewTextBoxColumn { Name = "Idx", HeaderText = "序号", ReadOnly = true, FillWeight = 10 };
            DataGridViewTextBoxColumn colName = new DataGridViewTextBoxColumn { Name = "Name", HeaderText = "大样名称（双击单元格可编辑）", FillWeight = 46 };
            DataGridViewTextBoxColumn colSize = new DataGridViewTextBoxColumn { Name = "Size", HeaderText = "图幅尺寸(mm)", ReadOnly = true, FillWeight = 18 };
            DataGridViewTextBoxColumn colMode = new DataGridViewTextBoxColumn { Name = "Mode", HeaderText = "图元类型", ReadOnly = true, FillWeight = 16 };

            _grid.Columns.AddRange(new DataGridViewColumn[] { colCheck, colIdx, colName, colSize, colMode });

            // 双击大样名称列直接进入编辑态
            _grid.CellDoubleClick += (s, e) =>
            {
                if (e.RowIndex >= 0 && e.ColumnIndex == 2)
                {
                    _grid.BeginEdit(true);
                }
            };

            _grid.CellContentClick += (s, e) =>
            {
                if (_isBinding || e.RowIndex < 0 || e.RowIndex >= _items.Count) return;
                if (e.ColumnIndex == 0)
                {
                    if (!_items[e.RowIndex].HasGeometry)
                    {
                        _grid.Rows[e.RowIndex].Cells[0].Value = false;
                        _grid.EndEdit();
                        return;
                    }
                    bool nextState = !_items[e.RowIndex].IsChecked;
                    _items[e.RowIndex].IsChecked = nextState;
                    _grid.Rows[e.RowIndex].Cells[0].Value = nextState;
                    _grid.EndEdit();
                    UpdateSummaryText();
                }
            };

            _grid.SelectionChanged += (s, e) =>
            {
                if (_isBinding) return;
                if (_grid.SelectedRows.Count > 0)
                {
                    int rowIdx = _grid.SelectedRows[0].Index;
                    if (rowIdx >= 0 && rowIdx < _items.Count)
                    {
                        _activeIndex = _items[rowIdx].Index;
                        UpdateCanvasBoxHighlight(_activeIndex);
                    }
                }
            };

            _grid.CellValueChanged += (s, e) =>
            {
                if (_isBinding || e.RowIndex < 0 || e.RowIndex >= _items.Count) return;
                DetailItem item = _items[e.RowIndex];
                if (e.ColumnIndex == 0)
                {
                    item.IsChecked = item.HasGeometry && Convert.ToBoolean(_grid.Rows[e.RowIndex].Cells[0].Value);
                    UpdateSummaryText();
                }
                else if (e.ColumnIndex == 2)
                {
                    string raw = _grid.Rows[e.RowIndex].Cells[2].Value?.ToString();
                    string cleaned = DetailClusterEngine.CleanFileName(raw);
                    if (!string.IsNullOrEmpty(cleaned))
                    {
                        item.Name = cleaned;
                        _grid.Rows[e.RowIndex].Cells[2].Value = cleaned;
                    }
                    else
                    {
                        _grid.Rows[e.RowIndex].Cells[2].Value = item.Name;
                    }
                }
            };

            Shown += (s, e) =>
            {
                _grid.EndEdit();
                _grid.Invalidate();
            };

            Panel bottomPanel = new Panel { Dock = DockStyle.Bottom, Height = 64, Padding = new Padding(12, 10, 12, 10) };

            FlowLayoutPanel leftBtnFlow = new FlowLayoutPanel
            {
                Dock = DockStyle.Left,
                AutoSize = true,
                FlowDirection = FlowDirection.LeftToRight,
                WrapContents = false,
                Margin = new Padding(0)
            };

            Button btnSelectAll = new Button
            {
                Text = "全选/反选",
                Width = 95,
                Height = 36,
                Margin = new Padding(0, 0, 10, 0)
            };
            btnSelectAll.Click += (s, e) =>
            {
                _isBinding = true;
                bool targetState = _items.Any(x => x.HasGeometry && !x.IsChecked);
                for (int i = 0; i < _items.Count; i++)
                {
                    bool actualState = _items[i].HasGeometry && targetState;
                    _items[i].IsChecked = actualState;
                    _grid.Rows[i].Cells[0].Value = actualState;
                }
                _grid.EndEdit();
                _grid.Invalidate();
                _isBinding = false;
                UpdateSummaryText();
            };

            Label lblTip = new Label
            {
                Text = "提示：点图面范围框拖动夹点调范围，调完点上方【重新识别】",
                AutoSize = true,
                ForeColor = Color.DimGray,
                Margin = new Padding(0, 11, 0, 0)
            };

            leftBtnFlow.Controls.Add(btnSelectAll);
            leftBtnFlow.Controls.Add(lblTip);

            FlowLayoutPanel rightBtnFlow = new FlowLayoutPanel
            {
                Dock = DockStyle.Right,
                AutoSize = true,
                FlowDirection = FlowDirection.RightToLeft,
                WrapContents = false,
                Margin = new Padding(0)
            };

            Button btnCancel = new Button
            {
                Text = "取消",
                Width = 90,
                Height = 36,
                Margin = new Padding(8, 0, 0, 0)
            };
            btnCancel.Click += (s, e) => Close();

            Button btnOk = new Button
            {
                Text = "确认入库",
                Width = 130,
                Height = 36,
                BackColor = Color.FromArgb(0, 120, 215),
                ForeColor = Color.White,
                FlatStyle = FlatStyle.Flat
            };
            btnOk.Click += (s, e) => ExecuteBatchExportAndClose();

            rightBtnFlow.Controls.Add(btnCancel);
            rightBtnFlow.Controls.Add(btnOk);

            bottomPanel.Controls.Add(leftBtnFlow);
            bottomPanel.Controls.Add(rightBtnFlow);

            Controls.Add(_grid);
            Controls.Add(topPanel);
            Controls.Add(bottomPanel);
        }

        // 修复 P1：在显式事务内更新中心编号的高度与居中坐标，确保拖动夹点后编号紧随新中心
        private void OnDatabaseObjectModified(object sender, ObjectEventArgs e)
        {
            if (_isInternalUpdating || e.DBObject == null) return;
            DetailItem item = _items.FirstOrDefault(x => x.BoxEntityId == e.DBObject.ObjectId);
            if (item == null) return;

            if (e.DBObject is Entity boxEnt && DetailClusterEngine.TryGetValidExtents(boxEnt, out Extents3d newBoxExt))
            {
                try
                {
                    _isInternalUpdating = true;
                    using (Transaction tr = _doc.Database.TransactionManager.StartTransaction())
                    {
                        if (item.LabelEntityId.IsValid && !item.LabelEntityId.IsErased &&
                            tr.GetObject(item.LabelEntityId, OpenMode.ForWrite, false, true) is DBText lbl)
                        {
                            double boxW = newBoxExt.MaxPoint.X - newBoxExt.MinPoint.X;
                            double boxH = newBoxExt.MaxPoint.Y - newBoxExt.MinPoint.Y;
                            double txtH = CalculateCenterLabelHeight(boxW, boxH);
                            Point3d centerPt = new Point3d(
                                (newBoxExt.MinPoint.X + newBoxExt.MaxPoint.X) * 0.5,
                                (newBoxExt.MinPoint.Y + newBoxExt.MaxPoint.Y) * 0.5,
                                0);
                            lbl.Height = txtH;
                            lbl.Position = centerPt;
                            lbl.AlignmentPoint = centerPt;
                            lbl.AdjustAlignment(_doc.Database);
                        }
                        tr.Commit();
                    }
                }
                catch
                {
                }
                finally
                {
                    _isInternalUpdating = false;
                }
            }
        }

        private void OnReclusterOrSyncBoxesClicked()
        {
            double newTol = (double)_numTol.Value;
            bool tolChanged = Math.Abs(newTol - _lastReclusterTol) > 1e-3;

            using (DocumentLock docLock = _doc.LockDocument())
            {
                try { _doc.Editor.SetImpliedSelection(new ObjectId[0]); } catch { }

                if (tolChanged)
                {
                    _currentTol = newTol;
                    _lastReclusterTol = newTol;
                    ErasePreviewEntitiesFromCanvas();
                    _items = DetailClusterEngine.AnalyzeAndCluster(_doc.Database, _candidateIds, _currentTol);
                    RebuildPreviewEntitiesOnCanvas();
                    BindGridData(_items.Count > 0 ? _items[0].Index : -1);
                    _doc.Editor.WriteMessage($"\n[xzrk] 已按新聚类间距 {_currentTol:F0}mm 重新识别，共 {_items.Count} 项。");
                    return;
                }

                HashSet<ObjectId> previewIds = GetAllPreviewEntityIds();
                int adjustedCount = 0;

                using (Transaction tr = _doc.Database.TransactionManager.StartTransaction())
                {
                    foreach (var item in _items)
                    {
                        if (!item.BoxEntityId.IsValid || item.BoxEntityId.IsErased) continue;
                        if (!(tr.GetObject(item.BoxEntityId, OpenMode.ForRead) is Entity boxEnt)) continue;
                        if (!DetailClusterEngine.TryGetValidExtents(boxEnt, out Extents3d currentBoxExt)) continue;

                        double pad = TukuConfig.BoxPadding;
                        Extents3d innerExt = new Extents3d(
                            new Point3d(currentBoxExt.MinPoint.X + pad, currentBoxExt.MinPoint.Y + pad, 0),
                            new Point3d(currentBoxExt.MaxPoint.X - pad, currentBoxExt.MaxPoint.Y - pad, 0));

                        bool moved = Math.Abs(innerExt.MinPoint.X - item.Bounds.MinPoint.X) > 5.0 ||
                                     Math.Abs(innerExt.MinPoint.Y - item.Bounds.MinPoint.Y) > 5.0 ||
                                     Math.Abs(innerExt.MaxPoint.X - item.Bounds.MaxPoint.X) > 5.0 ||
                                     Math.Abs(innerExt.MaxPoint.Y - item.Bounds.MaxPoint.Y) > 5.0;

                        if (moved)
                        {
                            adjustedCount++;
                            DetailClusterEngine.RecalculateItemByCustomBox(
                                _doc.Database,
                                _candidateIds,
                                previewIds,
                                item,
                                innerExt,
                                snapBoundsToEntities: false);
                        }
                    }
                    tr.Commit();
                }

                if (adjustedCount == 0)
                {
                    ErasePreviewEntitiesFromCanvas();
                    _items = DetailClusterEngine.AnalyzeAndCluster(_doc.Database, _candidateIds, _currentTol);
                    RebuildPreviewEntitiesOnCanvas();
                }
                else
                {
                    // 按先行后列、从左到右重新排序并重编号，确保夹点微调后顺序依然正确
                    _items = DetailClusterEngine.SortRowMajor(_items);
                    for (int i = 0; i < _items.Count; i++)
                    {
                        _items[i].Index = i + 1;
                    }
                    // 确保范围框与中心编号全部重绘对齐到最新位置
                    ErasePreviewEntitiesFromCanvas();
                    RebuildPreviewEntitiesOnCanvas();
                    _doc.Editor.WriteMessage($"\n[xzrk] 已根据图面夹点调整后的范围重新识别 {adjustedCount} 项大样。");
                }

                BindGridData(_activeIndex > 0 ? _activeIndex : (_items.Count > 0 ? _items[0].Index : -1));
            }
        }

        private void SyncAnyModifiedBoxesBeforeExport()
        {
            HashSet<ObjectId> previewIds = GetAllPreviewEntityIds();
            using (Transaction tr = _doc.Database.TransactionManager.StartTransaction())
            {
                foreach (var item in _items)
                {
                    if (!item.BoxEntityId.IsValid || item.BoxEntityId.IsErased) continue;
                    if (!(tr.GetObject(item.BoxEntityId, OpenMode.ForRead) is Entity boxEnt)) continue;
                    if (!DetailClusterEngine.TryGetValidExtents(boxEnt, out Extents3d currentBoxExt)) continue;

                    double pad = TukuConfig.BoxPadding;
                    Extents3d innerExt = new Extents3d(
                        new Point3d(currentBoxExt.MinPoint.X + pad, currentBoxExt.MinPoint.Y + pad, 0),
                        new Point3d(currentBoxExt.MaxPoint.X - pad, currentBoxExt.MaxPoint.Y - pad, 0));

                    bool moved = Math.Abs(innerExt.MinPoint.X - item.Bounds.MinPoint.X) > 5.0 ||
                                 Math.Abs(innerExt.MinPoint.Y - item.Bounds.MinPoint.Y) > 5.0 ||
                                 Math.Abs(innerExt.MaxPoint.X - item.Bounds.MaxPoint.X) > 5.0 ||
                                 Math.Abs(innerExt.MaxPoint.Y - item.Bounds.MaxPoint.Y) > 5.0;

                    if (moved)
                    {
                        DetailClusterEngine.RecalculateItemByCustomBox(
                            _doc.Database,
                            _candidateIds,
                            previewIds,
                            item,
                            innerExt,
                            snapBoundsToEntities: false);
                    }
                }
                tr.Commit();
            }
        }

        private void ExecuteBatchExportAndClose()
        {
            using (DocumentLock docLock = _doc.LockDocument())
            {
                try { _doc.Editor.SetImpliedSelection(new ObjectId[0]); } catch { }

                SyncAnyModifiedBoxesBeforeExport();
                HashSet<ObjectId> previewIds = GetAllPreviewEntityIds();
                ErasePreviewEntitiesFromCanvas();

                var toExport = _items.Where(x => x.IsChecked && x.HasGeometry && x.EntityIds.Count > 0).ToList();
                long batchTime = DateTimeOffset.UtcNow.ToUnixTimeSeconds();
                int okCount = 0;
                foreach (var item in toExport)
                {
                    ObjectId[] cleanIds = item.EntityIds.Where(id => !previewIds.Contains(id)).ToArray();
                    if (cleanIds.Length == 0) continue;

                    string reservedPath = DxfTransferService.ReserveOutputPath(_inboxDir, item.Name);
                    // 先原子写 .json 再导出 .dxf，避免后台轮询在 .dxf 落地瞬间读不到元数据
                    TukuConfig.WriteMetaJson(reservedPath, item, _sourceDwgName, batchTime);
                    string outPath = DxfTransferService.ExportToDxfPath(_doc.Database, cleanIds, item.BasePointWcs, reservedPath, out string errMsg);
                    if (outPath != null)
                    {
                        okCount++;
                        _doc.Editor.WriteMessage($"\n[xzrk] 已入库 [{item.Index}]: {Path.GetFileName(outPath)}");
                    }
                    else
                    {
                        try { File.Delete(Path.ChangeExtension(reservedPath, ".json")); } catch { }
                        _doc.Editor.WriteMessage($"\n[xzrk] 导出失败 [{item.Index}] {item.Name}: {errMsg}");
                    }
                }
                _doc.Editor.WriteMessage($"\n[xzrk] 大样批量入库完成！共成功导出 {okCount}/{toExport.Count} 项（含元数据）。");
            }
            Close();
        }

        private HashSet<ObjectId> GetAllPreviewEntityIds()
        {
            HashSet<ObjectId> set = new HashSet<ObjectId>();
            foreach (var item in _items)
            {
                if (item.BoxEntityId.IsValid) set.Add(item.BoxEntityId);
                if (item.LabelEntityId.IsValid) set.Add(item.LabelEntityId);
            }
            return set;
        }

        // 确保专用预览图层存在，防止意外保存时混入业务图层
        private ObjectId EnsurePreviewLayer(Transaction tr, Database db)
        {
            LayerTable lt = (LayerTable)tr.GetObject(db.LayerTableId, OpenMode.ForRead);
            if (lt.Has(TukuConfig.PreviewLayerName))
            {
                return lt[TukuConfig.PreviewLayerName];
            }
            lt.UpgradeOpen();
            using (LayerTableRecord ltr = new LayerTableRecord())
            {
                ltr.Name = TukuConfig.PreviewLayerName;
                ltr.IsPlottable = false;
                ObjectId layerId = lt.Add(ltr);
                tr.AddNewlyCreatedDBObject(ltr, true);
                return layerId;
            }
        }

        // 注意：范围框与中心编号为真实图元，置于专用非打印图层 XZRK_PREVIEW；若预览期间用户强行 QSAVE 后断电，可能随图纸保存
        private void RebuildPreviewEntitiesOnCanvas()
        {
            _isInternalUpdating = true;
            try
            {
                using (DocumentLock docLock = _doc.LockDocument())
                using (Transaction tr = _doc.Database.TransactionManager.StartTransaction())
                {
                    ObjectId targetSpaceId = (_targetSpaceId.IsValid && !_targetSpaceId.IsErased)
                        ? _targetSpaceId
                        : SymbolUtilityServices.GetBlockModelSpaceId(_doc.Database);

                    BlockTableRecord targetSpace = (BlockTableRecord)tr.GetObject(targetSpaceId, OpenMode.ForWrite);
                    EnsurePreviewLayer(tr, _doc.Database);
                    double pad = TukuConfig.BoxPadding;

                    foreach (var item in _items)
                    {
                        double minX = item.Bounds.MinPoint.X - pad;
                        double minY = item.Bounds.MinPoint.Y - pad;
                        double maxX = item.Bounds.MaxPoint.X + pad;
                        double maxY = item.Bounds.MaxPoint.Y + pad;

                        bool isSelected = (item.Index == _activeIndex);

                        Polyline box = new Polyline(4);
                        box.AddVertexAt(0, new Point2d(minX, minY), 0, 0, 0);
                        box.AddVertexAt(1, new Point2d(maxX, minY), 0, 0, 0);
                        box.AddVertexAt(2, new Point2d(maxX, maxY), 0, 0, 0);
                        box.AddVertexAt(3, new Point2d(minX, maxY), 0, 0, 0);
                        box.Closed = true;
                        box.Layer = TukuConfig.PreviewLayerName;
                        box.ColorIndex = isSelected ? 6 : 4;

                        ObjectId boxId = targetSpace.AppendEntity(box);
                        tr.AddNewlyCreatedDBObject(box, true);
                        item.BoxEntityId = boxId;

                        double boxW = maxX - minX;
                        double boxH = maxY - minY;
                        double txtH = CalculateCenterLabelHeight(boxW, boxH);
                        Point3d centerPt = new Point3d((minX + maxX) * 0.5, (minY + maxY) * 0.5, 0);

                        DBText centerNum = new DBText
                        {
                            Height = txtH,
                            TextString = item.Index.ToString(),
                            Layer = TukuConfig.PreviewLayerName,
                            ColorIndex = isSelected ? (short)1 : (short)2,
                            HorizontalMode = TextHorizontalMode.TextCenter,
                            VerticalMode = TextVerticalMode.TextVerticalMid,
                            Position = centerPt,
                            AlignmentPoint = centerPt
                        };
                        if (_songTiStyleId.IsValid)
                        {
                            centerNum.TextStyleId = _songTiStyleId;
                        }
                        centerNum.AdjustAlignment(_doc.Database);

                        ObjectId lblId = targetSpace.AppendEntity(centerNum);
                        tr.AddNewlyCreatedDBObject(centerNum, true);
                        item.LabelEntityId = lblId;
                    }
                    tr.Commit();
                }
                _doc.Editor.UpdateScreen();
            }
            finally
            {
                _isInternalUpdating = false;
            }
        }

        private void UpdateCanvasBoxHighlight(int activeIndex)
        {
            _isInternalUpdating = true;
            try
            {
                using (DocumentLock docLock = _doc.LockDocument())
                using (Transaction tr = _doc.Database.TransactionManager.StartTransaction())
                {
                    foreach (var item in _items)
                    {
                        bool isSelected = (item.Index == activeIndex);
                        if (item.BoxEntityId.IsValid && !item.BoxEntityId.IsErased &&
                            tr.GetObject(item.BoxEntityId, OpenMode.ForWrite, false, true) is Polyline box)
                        {
                            box.ColorIndex = isSelected ? 6 : 4;
                        }
                        if (item.LabelEntityId.IsValid && !item.LabelEntityId.IsErased &&
                            tr.GetObject(item.LabelEntityId, OpenMode.ForWrite, false, true) is DBText lbl)
                        {
                            lbl.ColorIndex = isSelected ? (short)1 : (short)2;
                        }
                    }
                    tr.Commit();
                }
                _doc.Editor.UpdateScreen();
            }
            catch
            {
            }
            finally
            {
                _isInternalUpdating = false;
            }
        }

        private void ErasePreviewEntitiesFromCanvas()
        {
            _isInternalUpdating = true;
            try
            {
                using (DocumentLock docLock = _doc.LockDocument())
                using (Transaction tr = _doc.Database.TransactionManager.StartTransaction())
                {
                    foreach (var item in _items)
                    {
                        if (item.BoxEntityId.IsValid && !item.BoxEntityId.IsErased)
                        {
                            DBObject obj = tr.GetObject(item.BoxEntityId, OpenMode.ForWrite, true);
                            obj?.Erase(true);
                            item.BoxEntityId = ObjectId.Null;
                        }
                        if (item.LabelEntityId.IsValid && !item.LabelEntityId.IsErased)
                        {
                            DBObject obj = tr.GetObject(item.LabelEntityId, OpenMode.ForWrite, true);
                            obj?.Erase(true);
                            item.LabelEntityId = ObjectId.Null;
                        }
                    }
                    tr.Commit();
                }
                _doc.Editor.UpdateScreen();
            }
            catch
            {
            }
            finally
            {
                _isInternalUpdating = false;
            }
        }

        protected override void OnFormClosed(FormClosedEventArgs e)
        {
            try
            {
                _doc.Database.ObjectModified -= OnDatabaseObjectModified;
                ErasePreviewEntitiesFromCanvas();
            }
            catch
            {
            }
            _onClosedCallback?.Invoke();
            base.OnFormClosed(e);
        }

        private void BindGridData(int activeIndex)
        {
            _isBinding = true;
            _activeIndex = activeIndex;
            _grid.Rows.Clear();
            int targetRow = 0;
            for (int i = 0; i < _items.Count; i++)
            {
                var item = _items[i];
                string titleSource = !item.HasGeometry
                    ? "空范围(无图元)"
                    : (item.HasExtractedTitle ? item.DetectMode : $"{item.DetectMode}(未命名)");
                int rowIdx = _grid.Rows.Add(item.IsChecked, item.Index, item.Name, $"{item.WidthMm:F0}×{item.HeightMm:F0}", titleSource);
                _grid.Rows[rowIdx].Cells[0].Value = item.IsChecked;
                if (!item.HasGeometry)
                {
                    _grid.Rows[rowIdx].DefaultCellStyle.ForeColor = Color.DarkGray;
                    _grid.Rows[rowIdx].Cells[0].ReadOnly = true;
                }
                else if (!item.HasExtractedTitle)
                {
                    _grid.Rows[rowIdx].Cells[2].Style.ForeColor = Color.Gray;
                }
                if (item.Index == activeIndex) targetRow = rowIdx;
            }
            if (_grid.Rows.Count > 0 && targetRow < _grid.Rows.Count)
            {
                _grid.ClearSelection();
                _grid.CurrentCell = _grid.Rows[targetRow].Cells[1];
                _grid.Rows[targetRow].Selected = true;
            }
            _grid.EndEdit();
            _isBinding = false;
            UpdateSummaryText();
            UpdateCanvasBoxHighlight(activeIndex);
        }

        private void UpdateSummaryText()
        {
            int checkedCount = _items.Count(x => x.IsChecked && x.HasGeometry);
            int noTitleCount = _items.Count(x => x.IsChecked && x.HasGeometry && !x.HasExtractedTitle);
            _lblSummary.Text = $"共识别 {_items.Count} 项，已勾选 {checkedCount} 项" + (noTitleCount > 0 ? $"（{noTitleCount} 项待命名）" : "");
        }
    }
}
