using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using Autodesk.AutoCAD.ApplicationServices;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.EditorInput;
using Autodesk.AutoCAD.Geometry;
using Autodesk.AutoCAD.GraphicsInterface;
using Autodesk.AutoCAD.Runtime;
using AcadApp = Autodesk.AutoCAD.ApplicationServices.Application;
using Polyline = Autodesk.AutoCAD.DatabaseServices.Polyline;

[assembly: CommandClass(typeof(MyToolBox.TukuCommands))]

namespace MyToolBox
{
    public class TukuCommands
    {
        private const string PreviewFontStyleName = "XZRK_SongTi";
        private static BatchPreviewForm _activePreviewForm;

        [CommandMethod("XZRK", CommandFlags.UsePickSet)]
        public void ExecuteXzrk()
        {
            Document doc = AcadApp.DocumentManager.MdiActiveDocument;
            Editor ed = doc.Editor;
            Database db = doc.Database;

            if (_activePreviewForm != null && !_activePreviewForm.IsDisposed)
            {
                _activePreviewForm.Close();
                _activePreviewForm = null;
            }

            PromptSelectionResult psr = ed.SelectImplied();
            if (psr.Status != PromptStatus.OK)
            {
                PromptSelectionOptions pso = new PromptSelectionOptions
                {
                    MessageForAdding = "\n请选择或框选要入库的大样图元 <直接回车进入目录设置>: "
                };
                psr = ed.GetSelection(pso);
            }

            if (psr.Status != PromptStatus.OK || psr.Value.Count == 0)
            {
                PromptKeywordOptions pko = new PromptKeywordOptions("\n[xzrk] 未选择对象。[设置入库目录(S)/退出(Q)] <退出>: ");
                pko.Keywords.Add("Set", "S", "设置目录(S)");
                pko.Keywords.Add("Quit", "Q", "退出(Q)");
                pko.AllowNone = true;

                PromptResult pkr = ed.GetKeywords(pko);
                if (pkr.Status == PromptStatus.OK && pkr.StringResult == "Set")
                {
                    TukuConfig.SelectAndSaveInboxDirectory(ed);
                }
                return;
            }

            ObjectId[] selectedIds = psr.Value.GetObjectIds();
            Extents3d overallBounds = GetOverallBounds(db, selectedIds);
            ObjectId songTiStyleId = EnsureSongTiTextStyle(db);

            List<Drawable> singlePreviewTransients = new List<Drawable>();
            ShowSingleRangeTransient(overallBounds, songTiStyleId, singlePreviewTransients);
            ed.UpdateScreen();

            try
            {
                while (true)
                {
                    PromptPointOptions ppo = new PromptPointOptions("\n指定基准点(单件入库) 或 [批量拆分入库(M)/设置目录(S)] <直接回车 = 左下角基准点>: ")
                    {
                        AllowNone = true
                    };
                    ppo.Keywords.Add("Multiple", "M", "批量拆分入库(M)");
                    ppo.Keywords.Add("Set", "S", "设置目录(S)");

                    PromptPointResult ppr = ed.GetPoint(ppo);
                    if (ppr.Status == PromptStatus.Cancel) return;

                    if (ppr.Status == PromptStatus.Keyword)
                    {
                        if (ppr.StringResult == "Set")
                        {
                            TukuConfig.SelectAndSaveInboxDirectory(ed);
                            continue;
                        }
                        if (ppr.StringResult == "Multiple")
                        {
                            ClearTransients(singlePreviewTransients);
                            ed.UpdateScreen();
                            RunBatchExtractAndImport(doc, selectedIds);
                            return;
                        }
                    }

                    string inboxDir = TukuConfig.EnsureInboxDirectory(ed);
                    if (string.IsNullOrEmpty(inboxDir)) return;

                    Point3d baseWcs = ppr.Status == PromptStatus.OK
                        ? ppr.Value.TransformBy(ed.CurrentUserCoordinateSystem)
                        : overallBounds.MinPoint;

                    string extractedName = DetailClusterEngine.ExtractSingleTitle(db, selectedIds, out bool hasTitle);
                    string reservedPath = DxfTransferService.ReserveOutputPath(inboxDir, extractedName);
                    DetailItem singleItem = new DetailItem
                    {
                        Index = 1,
                        Name = Path.GetFileNameWithoutExtension(reservedPath),
                        HasExtractedTitle = hasTitle,
                        DetectMode = "单件入库",
                        Bounds = overallBounds,
                        EntityIds = selectedIds.ToList(),
                        BasePointWcs = baseWcs
                    };
                    // 先原子写 .json 再导出 .dxf，避免后台轮询在 .dxf 落地瞬间读不到元数据
                    TukuConfig.WriteMetaJson(reservedPath, singleItem, Path.GetFileName(doc.Name));
                    string outPath = DxfTransferService.ExportToDxfPath(db, selectedIds, baseWcs, reservedPath, out string errMsg);
                    if (outPath != null)
                    {
                        ed.WriteMessage($"\n[xzrk] 已完成单件大样入库: {outPath}" + (hasTitle ? "" : "（未检测到图名，已按时间戳命名）"));
                    }
                    else
                    {
                        try { File.Delete(Path.ChangeExtension(reservedPath, ".json")); } catch { }
                        ed.WriteMessage($"\n[xzrk] 导出失败: {errMsg}");
                    }
                    return;
                }
            }
            finally
            {
                ClearTransients(singlePreviewTransients);
                ed.UpdateScreen();
            }
        }

        private void ShowSingleRangeTransient(Extents3d bounds, ObjectId songTiStyleId, List<Drawable> transients)
        {
            TransientManager tm = TransientManager.CurrentTransientManager;
            IntegerCollection viewNums = new IntegerCollection();
            double pad = TukuConfig.BoxPadding;

            double minX = bounds.MinPoint.X - pad;
            double minY = bounds.MinPoint.Y - pad;
            double maxX = bounds.MaxPoint.X + pad;
            double maxY = bounds.MaxPoint.Y + pad;

            Polyline box = new Polyline(4);
            box.AddVertexAt(0, new Point2d(minX, minY), 0, 0, 0);
            box.AddVertexAt(1, new Point2d(maxX, minY), 0, 0, 0);
            box.AddVertexAt(2, new Point2d(maxX, maxY), 0, 0, 0);
            box.AddVertexAt(3, new Point2d(minX, maxY), 0, 0, 0);
            box.Closed = true;
            box.ColorIndex = 6;

            double boxW = maxX - minX;
            double boxH = maxY - minY;
            double txtH = BatchPreviewForm.CalculateCenterLabelHeight(boxW, boxH);
            Point3d centerPt = new Point3d((minX + maxX) * 0.5, (minY + maxY) * 0.5, 0);

            DBText centerNum = new DBText
            {
                Height = txtH,
                TextString = "1",
                ColorIndex = 1,
                HorizontalMode = TextHorizontalMode.TextCenter,
                VerticalMode = TextVerticalMode.TextVerticalMid,
                Position = centerPt,
                AlignmentPoint = centerPt
            };
            if (songTiStyleId.IsValid)
            {
                centerNum.TextStyleId = songTiStyleId;
            }

            tm.AddTransient(box, TransientDrawingMode.DirectTopmost, 128, viewNums);
            tm.AddTransient(centerNum, TransientDrawingMode.DirectTopmost, 128, viewNums);
            transients.Add(box);
            transients.Add(centerNum);
        }

        private void ClearTransients(List<Drawable> transients)
        {
            if (transients.Count == 0) return;
            TransientManager tm = TransientManager.CurrentTransientManager;
            IntegerCollection viewNums = new IntegerCollection();
            foreach (Drawable d in transients)
            {
                tm.EraseTransient(d, viewNums);
                d.Dispose();
            }
            transients.Clear();
        }

        private void RunBatchExtractAndImport(Document doc, ObjectId[] selectedIds)
        {
            Editor ed = doc.Editor;
            Database db = doc.Database;

            string inboxDir = TukuConfig.EnsureInboxDirectory(ed);
            if (string.IsNullOrEmpty(inboxDir)) return;

            double currentTol = TukuConfig.DefaultTolerance;
            List<DetailItem> currentItems = DetailClusterEngine.AnalyzeAndCluster(db, selectedIds, currentTol);
            if (currentItems.Count == 0)
            {
                ed.WriteMessage("\n[xzrk] 选定区域内未识别到有效大样图元。");
                return;
            }

            try { ed.SetImpliedSelection(new ObjectId[0]); } catch { }

            ObjectId songTiStyleId = EnsureSongTiTextStyle(db);

            _activePreviewForm = new BatchPreviewForm(
                doc,
                selectedIds,
                currentItems,
                currentTol,
                inboxDir,
                songTiStyleId,
                () => { _activePreviewForm = null; });

            AcadApp.ShowModelessDialog(_activePreviewForm);
            ed.WriteMessage("\n[xzrk] 已打开大样批量确认窗口：可直接点击图纸滚轮缩放，或单击青色/洋红色范围框拖动夹点调整范围（调完点【重新识别】）。");
        }

        private ObjectId EnsureSongTiTextStyle(Database db)
        {
            using (Transaction tr = db.TransactionManager.StartTransaction())
            {
                TextStyleTable tst = (TextStyleTable)tr.GetObject(db.TextStyleTableId, OpenMode.ForRead);
                if (tst.Has(PreviewFontStyleName))
                {
                    ObjectId existingId = tst[PreviewFontStyleName];
                    tr.Commit();
                    return existingId;
                }

                tst.UpgradeOpen();
                using (TextStyleTableRecord tstr = new TextStyleTableRecord())
                {
                    tstr.Name = PreviewFontStyleName;
                    tstr.Font = new FontDescriptor("宋体", true, false, 0, 0);
                    ObjectId newId = tst.Add(tstr);
                    tr.AddNewlyCreatedDBObject(tstr, true);
                    tr.Commit();
                    return newId;
                }
            }
        }

        [CommandMethod("XZDC")]
        public void ExecuteXzdc()
        {
            Document doc = AcadApp.DocumentManager.MdiActiveDocument;
            Editor ed = doc.Editor;
            Database db = doc.Database;

            string inbox = TukuConfig.ReadInboxPath();
            if (string.IsNullOrEmpty(inbox) || !Directory.Exists(inbox))
            {
                ed.WriteMessage("\n[xzdc] 未找到入库目录，请先运行 xzrk 并按 S 设置。");
                return;
            }

            string queueDir = Path.Combine(inbox, "待插入");
            if (!Directory.Exists(queueDir))
            {
                ed.WriteMessage("\n[xzdc] 待插入队列为空。");
                return;
            }

            string[] files = Directory.GetFiles(queueDir)
                .Where(f => f.EndsWith(".dwg", StringComparison.OrdinalIgnoreCase) ||
                            f.EndsWith(".dxf", StringComparison.OrdinalIgnoreCase))
                .ToArray();

            if (files.Length == 0)
            {
                ed.WriteMessage("\n[xzdc] 待插入队列为空。");
                return;
            }

            foreach (string file in files)
            {
                string fName = Path.GetFileName(file);
                ed.WriteMessage($"\n[xzdc] 待插入: {fName}");

                PromptPointOptions ppo = new PromptPointOptions("\n指定插入点 [跳过(S)] <回车 = 当前视图中心>: ")
                {
                    AllowNone = true
                };
                ppo.Keywords.Add("Skip", "S", "跳过(S)");

                PromptPointResult ppr = ed.GetPoint(ppo);
                if (ppr.Status == PromptStatus.Cancel) break;
                if (ppr.Status == PromptStatus.Keyword && ppr.StringResult == "Skip") continue;

                Point3d insertWcs = ppr.Status == PromptStatus.OK
                    ? ppr.Value.TransformBy(ed.CurrentUserCoordinateSystem)
                    : ((Point3d)AcadApp.GetSystemVariable("VIEWCTR")).TransformBy(ed.CurrentUserCoordinateSystem);

                try
                {
                    DxfTransferService.InsertExternal1To1(db, file, insertWcs);
                    File.Delete(file);
                    ed.WriteMessage($"\n[xzdc] 已 1:1 插入并移出队列: {fName}");
                }
                catch (System.Exception ex)
                {
                    ed.WriteMessage($"\n[xzdc] 插入失败 ({ex.Message})，文件保留在队列中。");
                }
            }
        }

        private Extents3d GetOverallBounds(Database db, ObjectId[] ids)
        {
            Extents3d? total = null;
            using (Transaction tr = db.TransactionManager.StartTransaction())
            {
                foreach (ObjectId id in ids)
                {
                    if (tr.GetObject(id, OpenMode.ForRead) is Entity ent && DetailClusterEngine.TryGetValidExtents(ent, out Extents3d ext))
                    {
                        if (!total.HasValue) total = ext;
                        else
                        {
                            Extents3d cur = total.Value;
                            cur.AddExtents(ext);
                            total = cur;
                        }
                    }
                }
                tr.Commit();
            }
            return total ?? new Extents3d(Point3d.Origin, Point3d.Origin);
        }
    }
}
