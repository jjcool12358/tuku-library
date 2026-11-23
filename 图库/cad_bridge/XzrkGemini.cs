using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;
using System.Text.RegularExpressions;
using System.Windows.Forms;
using Autodesk.AutoCAD.ApplicationServices;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.EditorInput;
using Autodesk.AutoCAD.Geometry;
using Autodesk.AutoCAD.GraphicsInterface;
using Polyline = Autodesk.AutoCAD.DatabaseServices.Polyline;
using Autodesk.AutoCAD.Runtime;
using AcadApp = Autodesk.AutoCAD.ApplicationServices.Application;

[assembly: CommandClass(typeof(MyToolBox.TukuCommands))]

namespace MyToolBox
{
    public class TukuCommands
    {
        // Python 图库端以 UTF-8 读写共享路径；插件必须使用同一编码，避免中文路径乱码。
        private static readonly Encoding SharedFileEncoding = new UTF8Encoding(false);
        private static readonly Encoding StrictUtf8Encoding = new UTF8Encoding(false, true);

#if NET8_0
        static TukuCommands()
        {
            // .NET 8 默认不带 GBK 代码页，需要显式注册 CodePages provider。
            Encoding.RegisterProvider(CodePagesEncodingProvider.Instance);
        }
#endif

        // FolderBrowserDialog 需要显式父窗口，否则对话框可能出现在 CAD 主窗口后方。
        private sealed class AcadOwnerWindow : IWin32Window
        {
            public AcadOwnerWindow(IntPtr handle) { Handle = handle; }
            public IntPtr Handle { get; }
        }

        // 单个大样分组模型
        private class DetailGroup
        {
            public int Index { get; set; }
            public string Name { get; set; }
            public Extents3d Bounds { get; set; }
            public List<ObjectId> EntityIds { get; set; } = new List<ObjectId>();
            public Point3d BasePointWcs { get; set; }
            public GroupSource Source { get; set; }
            public string GroupingReason { get; set; }
            public double Confidence { get; set; } = 1.0;
        }

        private enum GroupSource
        {
            ManualSelection,
            BlockSelection,
            ExistingSelection
        }

        // AutoCAD 2020 的 .NET Framework 环境不保证带 System.ValueTuple，
        // 图名候选使用普通类型，避免程序集加载成功但命令未注册。
        private sealed class TextCandidate
        {
            public string Text { get; set; }
            public double Height { get; set; }
            public double Y { get; set; }
        }

        // =========================================================================
        // 1. 命令入口：XZRK / XZRKNET（支持单次无损导出 & M 键批量拆分可视化预览导出）
        // =========================================================================
        [CommandMethod("XZRK", CommandFlags.UsePickSet)]
        public void ExecuteXzrk()
        {
            ExecuteXzrkCore();
        }

        [CommandMethod("XZRKNET", CommandFlags.UsePickSet)]
        public void ExecuteXzrkNet()
        {
            ExecuteXzrkCore();
        }

        private void ExecuteXzrkCore()
        {
            Document doc = AcadApp.DocumentManager.MdiActiveDocument;
            Editor ed = doc.Editor;

            // 1. 有预选集时保留“先选后输命令”的习惯；没有预选集时先选工作流，
            // 避免用户为了进入多组模式还必须先经历一次无效的普通选择提示。
            PromptSelectionResult psr = ed.SelectImplied();
            if (psr.Status != PromptStatus.OK)
            {
                while (true)
                {
                    PromptKeywordOptions actionOptions = new PromptKeywordOptions(
                        "\n[xzrk] 选择工作流 [多组拆分(M)/单张入库(S)/设置目录(D)] <多组拆分>: ")
                    {
                        AllowNone = true
                    };
                    actionOptions.Keywords.Add("Multiple", "M", "多组拆分(M)");
                    actionOptions.Keywords.Add("Single", "S", "单张入库(S)");
                    actionOptions.Keywords.Add("SetDir", "D", "设置目录(D)");

                    PromptResult actionResult = ed.GetKeywords(actionOptions);
                    if (actionResult.Status == PromptStatus.Cancel)
                    {
                        ed.WriteMessage("\n[xzrk] 已取消。");
                        return;
                    }

                    if (actionResult.Status == PromptStatus.OK &&
                        actionResult.StringResult == "SetDir")
                    {
                        SelectAndSaveInboxDirectory(ed);
                        continue;
                    }

                    // 空回车默认多组拆分；没有预选集时，关键字也不会与
                    // PromptSelectionOptions 的交互混在一起。
                    if (actionResult.Status != PromptStatus.OK ||
                        actionResult.StringResult != "Single")
                    {
                        RunBatchExport(doc, null);
                        return;
                    }

                    PromptSelectionOptions pso = new PromptSelectionOptions
                    {
                        MessageForAdding = "\n选择要入库的一组图元: "
                    };
                    psr = ed.GetSelection(pso);
                    if (psr.Status == PromptStatus.Cancel)
                    {
                        ed.WriteMessage("\n[xzrk] 已取消。");
                        return;
                    }
                    if (psr.Status != PromptStatus.OK ||
                        psr.Value == null ||
                        psr.Value.Count == 0)
                    {
                        ed.WriteMessage("\n[xzrk] 未选择任何图元。");
                        return;
                    }
                    break;
                }
            }

            ObjectId[] selectedIds = psr.Value.GetObjectIds();

            // 2. 询问基点或批量模式
            while (true)
            {
                PromptPointOptions ppo = new PromptPointOptions("\n指定基点或 [批量拆分导出(M)/设置目录(S)] <直接回车 = 左下角>: ")
                {
                    AllowNone = true
                };
                ppo.Keywords.Add("Multiple", "M", "批量拆分导出(M)");
                ppo.Keywords.Add("Set", "S", "设置目录(S)");

                PromptPointResult ppr = ed.GetPoint(ppo);

                if (ppr.Status == PromptStatus.Cancel)
                {
                    ed.WriteMessage("\n[xzrk] 已取消。");
                    return;
                }
                if (ppr.Status == PromptStatus.Keyword)
                {
                    if (ppr.StringResult == "Set")
                    {
                        SelectAndSaveInboxDirectory(ed);
                        ed.WriteMessage("\n[xzrk] 已退出。");
                        return;
                    }
                    if (ppr.StringResult == "Multiple")
                    {
                        RunBatchExport(doc, selectedIds);
                        return;
                    }
                }

                // 单次导出模式
                string inboxDir = EnsureInboxDirectory(ed);
                if (string.IsNullOrEmpty(inboxDir)) return;

                Point3d baseWcs;
                if (ppr.Status == PromptStatus.OK)
                {
                    // UCS 转 WCS
                    baseWcs = ppr.Value.TransformBy(ed.CurrentUserCoordinateSystem);
                }
                else
                {
                    // 直接回车：取包围盒左下角
                    Extents3d? ext = GetSelectionBounds(doc.Database, selectedIds);
                    if (ext.HasValue)
                    {
                        baseWcs = ext.Value.MinPoint;
                    }
                    else
                    {
                        baseWcs = Point3d.Origin;
                        ed.WriteMessage("\n[xzrk] 无法计算有效包围盒，基点回退为 (0,0,0)。");
                    }
                }

                string fileName = "XZRK" + DateTime.Now.ToString("yyyyMMddHHmmss");
                string outPath = ExportGroupToDxf(doc.Database, selectedIds, baseWcs, inboxDir, fileName, out string errMsg);
                if (outPath != null)
                {
                    ed.WriteMessage($"\n[xzrk] 已存入: {outPath}");
                    ed.WriteMessage("\n[xzrk] 名称请在图库里修改（此文件名为占位名）");
                }
                else
                {
                    ed.WriteMessage($"\n[xzrk] 导出失败: {errMsg}");
                }
                return;
            }
        }

        // =========================================================================
        // 2. 命令入口：XZDC / XZDCNET（从图库队列 1:1 插入，保留源图单位）
        // =========================================================================
        [CommandMethod("XZDC")]
        public void ExecuteXzdc()
        {
            ExecuteXzdcCore();
        }

        [CommandMethod("XZDCNET")]
        public void ExecuteXzdcNet()
        {
            ExecuteXzdcCore();
        }

        private void ExecuteXzdcCore()
        {
            Document doc = AcadApp.DocumentManager.MdiActiveDocument;
            Editor ed = doc.Editor;
            Database db = doc.Database;

            string inbox = ReadSharedInboxPath();
            if (string.IsNullOrEmpty(inbox) || !Directory.Exists(inbox))
            {
                ed.WriteMessage("\n[xzdc] 未找到入库目录，请先运行一次 xzrk 并按 S 设置。");
                return;
            }

            string queueDir = Path.Combine(inbox, "待插入");
            if (!Directory.Exists(queueDir))
            {
                ed.WriteMessage("\n[xzdc] 待插入队列为空。请先在图库软件中点击「插入到 CAD」。");
                return;
            }

            string[] files = Directory.GetFiles(queueDir)
                .Where(f => f.EndsWith(".dwg", StringComparison.OrdinalIgnoreCase) ||
                            f.EndsWith(".dxf", StringComparison.OrdinalIgnoreCase))
                .OrderBy(f => f, StringComparer.OrdinalIgnoreCase)
                .ToArray();

            if (files.Length == 0)
            {
                ed.WriteMessage("\n[xzdc] 待插入队列为空。请先在图库软件中点击「插入到 CAD」。");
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
                if (ppr.Status == PromptStatus.Cancel)
                {
                    ed.WriteMessage("\n[xzdc] 已终止后续插入。");
                    break;
                }
                if (ppr.Status == PromptStatus.Keyword && ppr.StringResult == "Skip")
                {
                    ed.WriteMessage("\n[xzdc] 已跳过，文件保留在队列中。");
                    continue;
                }

                Point3d insertWcs;
                if (ppr.Status == PromptStatus.OK)
                {
                    insertWcs = ppr.Value.TransformBy(ed.CurrentUserCoordinateSystem);
                }
                else
                {
                    // 回车时以当前视图中心作为插入点；该点已经是 WCS。
                    using (ViewTableRecord view = ed.GetCurrentView())
                    {
                        insertWcs = view.Target;
                    }
                }

                bool inserted = false;
                try
                {
                    InsertExternalDrawing1To1(db, file, insertWcs);
                    inserted = true;
                    ed.WriteMessage($"\n[xzdc] 已 1:1 插入: {fName}");
                }
                catch (System.Exception ex)
                {
                    ed.WriteMessage($"\n[xzdc] 插入失败 ({ex.Message})，文件保留在队列中。");
                }

                if (inserted)
                {
                    try
                    {
                        File.Delete(file);
                        ed.WriteMessage("\n[xzdc] 已移出待插入队列。");
                    }
                    catch (System.Exception deleteEx)
                    {
                        ed.WriteMessage($"\n[xzdc] 插入成功，但未能移出队列 ({deleteEx.Message})，文件保留。");
                    }
                }
            }
        }
        // =========================================================================
        // 3. 批量拆分预览、改名与导出调度
        // =========================================================================
        private void RunBatchExport(Document doc, ObjectId[] selectedIds)
        {
            Editor ed = doc.Editor;
            Database db = doc.Database;

            string inboxDir = EnsureInboxDirectory(ed);
            if (string.IsNullOrEmpty(inboxDir)) return;

            List<DetailGroup> groups = new List<DetailGroup>();
            HashSet<ObjectId> assignedIds = new HashSet<ObjectId>();
            List<Drawable> transients = new List<Drawable>();
            string namePrefix = "XZRK" + DateTime.Now.ToString("yyyyMMddHHmmss");
            bool collecting = true;

            try
            {
                ed.WriteMessage("\n[xzrk] 批量拆图按“组”进行：每次框选一个大样，回车结束。");
                ed.WriteMessage("\n[xzrk] 插件不再根据间距或包围盒猜测分组，避免把相邻大样、轴网和说明连成一组。");

                // 用预选集调用 M 时，当前选择可能是一整张图，因此不自动视为一个大样。
                if (selectedIds != null && selectedIds.Length > 0)
                {
                    PromptKeywordOptions initialChoice = new PromptKeywordOptions(
                        "\n[逐组重新框选(R)/当前预选作为第1组(C)] <R>: ")
                    {
                        AllowNone = true
                    };
                    initialChoice.Keywords.Add("Reselect", "R", "逐组框选(R)");
                    initialChoice.Keywords.Add("Current", "C", "当前预选作为一组(C)");
                    PromptResult initialResult = ed.GetKeywords(initialChoice);

                    if (initialResult.Status == PromptStatus.Cancel)
                    {
                        ed.WriteMessage("\n[xzrk] 已取消批量导出。");
                        return;
                    }

                    if (initialResult.Status == PromptStatus.OK &&
                        initialResult.StringResult == "Current")
                    {
                        int duplicateCount;
                        int skippedCount;
                        string createError;
                        DetailGroup firstGroup = CreateDetailGroup(
                            db,
                            selectedIds,
                            assignedIds,
                            namePrefix,
                            1,
                            GroupSource.ExistingSelection,
                            out duplicateCount,
                            out skippedCount,
                            out createError);

                        if (firstGroup != null)
                        {
                            groups.Add(firstGroup);
                            WriteCreatedGroupMessage(ed, firstGroup, duplicateCount, skippedCount);
                            // 一组只对应一次明确框选。立即进入审核，避免继续停留在
                            // GetSelection 的多选循环中，把后续审核按键误当成选择输入。
                            collecting = false;
                        }
                        else
                        {
                            ed.WriteMessage($"\n[xzrk] 当前预选无法作为大样导出：{createError}");
                        }
                    }
                }

                while (true)
                {
                    ClearTransients(transients);
                    ShowPreviewTransients(groups, transients);

                    if (collecting)
                    {
                        PromptSelectionOptions selectionOptions = new PromptSelectionOptions
                        {
                            MessageForAdding =
                                $"\n框选第 {groups.Count + 1} 个大样，回车进入审核: "
                        };

                        PromptSelectionResult selectionResult = ed.GetSelection(selectionOptions);
                        if (selectionResult.Status == PromptStatus.Cancel)
                        {
                            ed.WriteMessage("\n[xzrk] 已取消批量导出。");
                            return;
                        }
                        if (selectionResult.Status == PromptStatus.None)
                        {
                            if (groups.Count == 0)
                            {
                                ed.WriteMessage("\n[xzrk] 尚未选择任何大样，已退出。");
                                return;
                            }
                            collecting = false;
                            continue;
                        }
                        if (selectionResult.Status != PromptStatus.OK ||
                            selectionResult.Value == null ||
                            selectionResult.Value.Count == 0)
                        {
                            ed.WriteMessage("\n[xzrk] 当前选择无效，请重新框选。");
                            continue;
                        }

                        int duplicateCount;
                        int skippedCount;
                        string createError;
                        DetailGroup group = CreateDetailGroup(
                            db,
                            selectionResult.Value.GetObjectIds(),
                            assignedIds,
                            namePrefix,
                            groups.Count + 1,
                            GroupSource.ManualSelection,
                            out duplicateCount,
                            out skippedCount,
                            out createError);

                        if (group == null)
                        {
                            ed.WriteMessage($"\n[xzrk] 本组未加入：{createError}");
                            continue;
                        }

                        groups.Add(group);
                        WriteCreatedGroupMessage(ed, group, duplicateCount, skippedCount);
                        // 每次框选完成后立即退出选择状态并进入审核；需要下一组时按 A。
                        collecting = false;
                        continue;
                    }

                    WriteBatchSummary(ed, groups);

                    // 批量模式同样不在 CAD 端询问名称。磁盘文件使用时间戳占位名，
                    // 预览中提取的图名只用于用户核对分组。
                    PromptKeywordOptions reviewOptions = new PromptKeywordOptions(
                        "\n[确认导出(Y)/继续添加(A)/重做最后(R)/撤销最后(U)/取消(N)] <Y>: ")
                    {
                        AllowNone = true
                    };
                    reviewOptions.Keywords.Add("Yes", "Y", "确认导出(Y)");
                    reviewOptions.Keywords.Add("Add", "A", "继续添加(A)");
                    reviewOptions.Keywords.Add("Redo", "R", "重做最后(R)");
                    reviewOptions.Keywords.Add("Undo", "U", "撤销最后(U)");
                    reviewOptions.Keywords.Add("No", "N", "取消(N)");

                    PromptResult reviewResult = ed.GetKeywords(reviewOptions);
                    if (reviewResult.Status == PromptStatus.Cancel ||
                        (reviewResult.Status == PromptStatus.OK && reviewResult.StringResult == "No"))
                    {
                        ed.WriteMessage("\n[xzrk] 已取消批量导出。");
                        return;
                    }

                    if (reviewResult.Status == PromptStatus.OK && reviewResult.StringResult == "Add")
                    {
                        collecting = true;
                        continue;
                    }
                    if (reviewResult.Status == PromptStatus.OK && reviewResult.StringResult == "Undo")
                    {
                        UndoLastGroup(groups, assignedIds, ed);
                        collecting = true;
                        continue;
                    }
                    if (reviewResult.Status == PromptStatus.OK && reviewResult.StringResult == "Redo")
                    {
                        RedoLastGroup(db, ed, groups, assignedIds, namePrefix);
                        continue;
                    }

                    // 空回车等于确认。图名仅用于预览，不参与磁盘文件名。
                    int okCount = 0;
                    string batchPrefix = "XZRK" + DateTime.Now.ToString("yyyyMMddHHmmss");
                    foreach (var g in groups)
                    {
                        string safeName = $"{batchPrefix}_{g.Index:000}";
                        string outPath = ExportGroupToDxf(db, g.EntityIds.ToArray(), g.BasePointWcs, inboxDir, safeName, out string errMsg);
                        if (outPath != null)
                        {
                            okCount++;
                            ed.WriteMessage($"\n[xzrk] 已导出 [{g.Index}]: {Path.GetFileName(outPath)}");
                        }
                        else
                        {
                            ed.WriteMessage($"\n[xzrk] 导出失败 [{g.Index}] {g.Name}: {errMsg}");
                        }
                    }
                    ed.WriteMessage($"\n[xzrk] 批量处理完成！成功入库 {okCount}/{groups.Count} 个大样。");
                    return;
                }
            }
            finally
            {
                ClearTransients(transients);
            }
        }

        // =========================================================================
        // 4. 确定性分组（用户逐组框选 + 图名预览）
        // =========================================================================
        private DetailGroup CreateDetailGroup(
            Database db,
            ObjectId[] ids,
            HashSet<ObjectId> assignedIds,
            string namePrefix,
            int index,
            GroupSource requestedSource,
            out int duplicateCount,
            out int skippedCount,
            out string errorMessage)
        {
            duplicateCount = 0;
            skippedCount = 0;
            errorMessage = null;

            List<ObjectId> memberIds = new List<ObjectId>();
            HashSet<ObjectId> localIds = new HashSet<ObjectId>();
            Extents3d bounds = default(Extents3d);
            bool hasBounds = false;
            int blockCount = 0;

            using (Transaction tr = db.TransactionManager.StartTransaction())
            {
                foreach (ObjectId id in ids ?? new ObjectId[0])
                {
                    if (!id.IsValid || !localIds.Add(id)) continue;
                    if (assignedIds.Contains(id))
                    {
                        duplicateCount++;
                        continue;
                    }

                    Entity ent = tr.GetObject(id, OpenMode.ForRead) as Entity;
                    if (ent == null) continue;

                    Extents3d entityBounds;
                    try
                    {
                        entityBounds = ent.GeometricExtents;
                    }
                    catch
                    {
                        skippedCount++;
                        continue;
                    }

                    if (!IsUsableBounds(entityBounds))
                    {
                        skippedCount++;
                        continue;
                    }

                    if (!hasBounds)
                    {
                        bounds = entityBounds;
                        hasBounds = true;
                    }
                    else
                    {
                        bounds.AddExtents(entityBounds);
                    }

                    if (ent is BlockReference) blockCount++;
                    memberIds.Add(id);
                }

                if (memberIds.Count == 0)
                {
                    errorMessage = duplicateCount > 0
                        ? "所选图元都已归入其他大样"
                        : "没有可导出的实体（空对象或构造线已跳过）";
                    tr.Commit();
                    return null;
                }

                GroupSource actualSource = requestedSource;
                if (blockCount == 1 && memberIds.Count == 1)
                    actualSource = GroupSource.BlockSelection;

                DetailGroup group = new DetailGroup
                {
                    Index = index,
                    Bounds = bounds,
                    EntityIds = memberIds,
                    BasePointWcs = bounds.MinPoint,
                    Source = actualSource,
                    GroupingReason = $"用户明确选择的 {memberIds.Count} 个图元",
                    Confidence = 1.0
                };
                group.Name = ExtractBestDetailName(tr, memberIds, namePrefix, index);
                tr.Commit();

                foreach (ObjectId id in memberIds)
                    assignedIds.Add(id);
                return group;
            }
        }

        private void UndoLastGroup(List<DetailGroup> groups, HashSet<ObjectId> assignedIds, Editor ed)
        {
            if (groups.Count == 0)
            {
                ed.WriteMessage("\n[xzrk] 当前没有可撤销的大样。");
                return;
            }

            DetailGroup last = groups[groups.Count - 1];
            foreach (ObjectId id in last.EntityIds)
                assignedIds.Remove(id);
            groups.RemoveAt(groups.Count - 1);
            ed.WriteMessage($"\n[xzrk] 已撤销第 {last.Index} 组，可重新框选。");
        }

        private void RedoLastGroup(
            Database db,
            Editor ed,
            List<DetailGroup> groups,
            HashSet<ObjectId> assignedIds,
            string namePrefix)
        {
            if (groups.Count == 0)
            {
                ed.WriteMessage("\n[xzrk] 当前没有可重做的大样。");
                return;
            }

            int groupIndex = groups.Count - 1;
            DetailGroup oldGroup = groups[groupIndex];
            foreach (ObjectId id in oldGroup.EntityIds)
                assignedIds.Remove(id);

            PromptSelectionOptions selectionOptions = new PromptSelectionOptions
            {
                MessageForAdding = $"\n重新框选第 {oldGroup.Index} 个大样: "
            };
            PromptSelectionResult selectionResult = ed.GetSelection(selectionOptions);
            if (selectionResult.Status != PromptStatus.OK ||
                selectionResult.Value == null ||
                selectionResult.Value.Count == 0)
            {
                foreach (ObjectId id in oldGroup.EntityIds)
                    assignedIds.Add(id);
                ed.WriteMessage("\n[xzrk] 未更换任何对象，保留原分组。");
                return;
            }

            int duplicateCount;
            int skippedCount;
            string createError;
            DetailGroup replacement = CreateDetailGroup(
                db,
                selectionResult.Value.GetObjectIds(),
                assignedIds,
                namePrefix,
                oldGroup.Index,
                GroupSource.ManualSelection,
                out duplicateCount,
                out skippedCount,
                out createError);

            if (replacement == null)
            {
                foreach (ObjectId id in oldGroup.EntityIds)
                    assignedIds.Add(id);
                ed.WriteMessage($"\n[xzrk] 重做失败，保留原分组：{createError}");
                return;
            }

            groups[groupIndex] = replacement;
            WriteCreatedGroupMessage(ed, replacement, duplicateCount, skippedCount);
        }

        private void WriteCreatedGroupMessage(
            Editor ed,
            DetailGroup group,
            int duplicateCount,
            int skippedCount)
        {
            ed.WriteMessage(
                $"\n[xzrk] 已记录 [{group.Index}] {group.Name}，共 {group.EntityIds.Count} 个图元。");
            if (duplicateCount > 0)
                ed.WriteMessage($"\n[xzrk] 跳过 {duplicateCount} 个已归入其他大样的重复图元。");
            if (skippedCount > 0)
                ed.WriteMessage($"\n[xzrk] 跳过 {skippedCount} 个无有效边界或无法导出的对象。");
        }

        private void WriteBatchSummary(Editor ed, List<DetailGroup> groups)
        {
            ed.WriteMessage("\n==============================================");
            ed.WriteMessage($"\n[xzrk] 已框选 {groups.Count} 个独立大样：");
            foreach (DetailGroup group in groups)
            {
                string source;
                if (group.Source == GroupSource.BlockSelection)
                    source = "单个图块";
                else if (group.Source == GroupSource.ExistingSelection)
                    source = "当前预选";
                else
                    source = "逐组框选";
                ed.WriteMessage(
                    $"\n  [{group.Index}] {group.Name} ({source}, {group.EntityIds.Count} 个图元)");
            }
            ed.WriteMessage("\n==============================================");
        }

        // RAY/XLINE 或空块可能返回天文数字或非有限包围盒，统一过滤，避免预览和基点异常。
        private static bool IsFinite(double value)
        {
            return !double.IsNaN(value) && !double.IsInfinity(value);
        }

        private static bool IsUsableBounds(Extents3d bounds)
        {
            Point3d min = bounds.MinPoint;
            Point3d max = bounds.MaxPoint;
            return IsFinite(min.X) && IsFinite(min.Y) && IsFinite(min.Z) &&
                   IsFinite(max.X) && IsFinite(max.Y) && IsFinite(max.Z) &&
                   Math.Abs(min.X) <= 1e8 && Math.Abs(min.Y) <= 1e8 &&
                   Math.Abs(max.X) <= 1e8 && Math.Abs(max.Y) <= 1e8 &&
                   max.X >= min.X && max.Y >= min.Y && max.Z >= min.Z;
        }

        // 四级穿透式图名提取（外层文字 -> 块属性 -> 递归块定义内文字 -> 有效块名）
        private string ExtractBestDetailName(Transaction tr, List<ObjectId> ids, string fallbackPrefix, int idx)
        {
            List<TextCandidate> candidates = new List<TextCandidate>();

            foreach (ObjectId id in ids)
            {
                Entity ent = tr.GetObject(id, OpenMode.ForRead) as Entity;
                if (ent != null) CollectEntityTexts(tr, ent, 0.0, 0, candidates);
            }

            string bestName = null;
            double bestScore = double.MinValue;

            foreach (var c in candidates)
            {
                string cleaned = CleanFileName(c.Text);
                // 过滤掉过短字符及纯数字尺寸标注
                if (cleaned.Length > 1 && !double.TryParse(cleaned, out _))
                {
                    double score = (c.Height > 0 ? c.Height : 3.5) * 100.0 - c.Y * 0.01;
                    if (score > bestScore)
                    {
                        bestScore = score;
                        bestName = cleaned;
                    }
                }
            }

            return !string.IsNullOrEmpty(bestName) ? bestName : $"{fallbackPrefix}_{idx}";
        }

        private void CollectEntityTexts(Transaction tr, Entity ent, double offsetY, int depth, List<TextCandidate> results)
        {
            if (depth > 5) return;

            if (ent is DBText dbText)
            {
                results.Add(new TextCandidate
                {
                    Text = dbText.TextString,
                    Height = dbText.Height,
                    Y = dbText.Position.Y + offsetY
                });
            }
            else if (ent is MText mText)
            {
                // MText.Text 属性自动剥离了所有格式控制符，极其干净！
                results.Add(new TextCandidate
                {
                    Text = mText.Text,
                    Height = mText.TextHeight,
                    Y = mText.Location.Y + offsetY
                });
            }
            else if (ent is BlockReference br)
            {
                // 1. 提取属性块的属性值 (AttributeReference)
                foreach (ObjectId attId in br.AttributeCollection)
                {
                    if (tr.GetObject(attId, OpenMode.ForRead) is AttributeReference attRef)
                    {
                        results.Add(new TextCandidate
                        {
                            Text = attRef.TextString,
                            Height = attRef.Height,
                            Y = attRef.Position.Y + offsetY
                        });
                    }
                }

                // 2. 递归穿透块定义内部子实体
                ObjectId btrId = br.IsDynamicBlock ? br.DynamicBlockTableRecord : br.BlockTableRecord;
                if (btrId.IsValid && tr.GetObject(btrId, OpenMode.ForRead) is BlockTableRecord btr)
                {
                    foreach (ObjectId subId in btr)
                    {
                        if (tr.GetObject(subId, OpenMode.ForRead) is Entity subEnt)
                        {
                            CollectEntityTexts(tr, subEnt, br.Position.Y + offsetY, depth + 1, results);
                        }
                    }

                    // 3. 真实块名保底（排除 *U / A$C 匿名块）
                    string effName = br.IsDynamicBlock ? br.Name : btr.Name;
                    if (!string.IsNullOrEmpty(effName) && !effName.StartsWith("*") && !effName.StartsWith("A$C", StringComparison.OrdinalIgnoreCase))
                    {
                        results.Add(new TextCandidate
                        {
                            Text = effName,
                            Height = 1.0,
                            Y = 0.0
                        });
                    }
                }
            }
        }

        private string CleanFileName(string raw)
        {
            if (string.IsNullOrWhiteSpace(raw)) return string.Empty;

            // 剥离 AutoCAD MText/格式化控制符，避免预览标题出现怪字符。
            string s = Regex.Replace(raw, @"\\[fFhHwWcCaApPqQtT][^;]*;", "");
            s = Regex.Replace(s, @"\\P", " ", RegexOptions.IgnoreCase);
            s = Regex.Replace(s, @"[\x00-\x1F\x7F]", " ");
            foreach (char invalid in Path.GetInvalidFileNameChars())
            {
                s = s.Replace(invalid.ToString(), "");
            }
            s = Regex.Replace(s, @"\s+", " ").Trim(' ', '.', '-');
            if (s.Length > 40) s = s.Substring(0, 40).TrimEnd(' ', '.');
            if (s.Length == 0) return string.Empty;

            // Windows 设备名不能作为文件名（即使带扩展名也不允许）。
            string stem = s;
            int dot = stem.IndexOf('.');
            if (dot >= 0) stem = stem.Substring(0, dot);
            stem = stem.TrimEnd(' ', '.').ToUpperInvariant();
            if (stem == "CON" || stem == "PRN" || stem == "AUX" || stem == "NUL" ||
                Regex.IsMatch(stem, @"^COM[1-9]$") || Regex.IsMatch(stem, @"^LPT[1-9]$"))
            {
                s = "_" + s;
            }
            return s;
        }

        // =========================================================================
        // 5. 纯内存 Side Database 无损克隆导出 DXF（毫秒级、零闪烁、不炸块）
        // =========================================================================
        private string ExportGroupToDxf(Database sourceDb, ObjectId[] entityIds, Point3d baseWcs, string outDir, string baseName, out string errorMsg)
        {
            errorMsg = null;
            string outPath = Path.Combine(outDir, baseName + ".dxf");
            int dupIdx = 1;
            while (File.Exists(outPath))
            {
                dupIdx++;
                outPath = Path.Combine(outDir, $"{baseName}_{dupIdx}.dxf");
            }

            try
            {
                ObjectIdCollection objIds = new ObjectIdCollection(entityIds);

                // 在纯内存中创建后台无界面数据库，完全不打开文档窗口
                using (Database destDb = new Database(true, true))
                {
                    // 保留源图单位，不能把结构图强行改成毫米。
                    destDb.Insunits = sourceDb.Insunits;

                    // DXF 是独立图库文件：把几何平移到以所选基点为原点，
                    // 并用统一的 INSBASE=0 保存。这样同一大样从图中不同位置
                    // 导出时内容指纹一致，后续插入时仍能把基点准确放到插入点。
                    destDb.Insbase = Point3d.Origin;

                    ObjectId destMsId = SymbolUtilityServices.GetBlockModelSpaceId(destDb);
                    using (IdMapping mapping = new IdMapping())
                    {
                        // 无损深拷贝所选对象（保留块定义、嵌套块、动态块、图层、线型）
                        sourceDb.WblockCloneObjects(objIds, destMsId, mapping, DuplicateRecordCloning.Ignore, false);
                    }

                    Matrix3d translation = Matrix3d.Displacement(
                        new Vector3d(-baseWcs.X, -baseWcs.Y, -baseWcs.Z));
                    using (Transaction tr = destDb.TransactionManager.StartTransaction())
                    {
                        BlockTableRecord modelSpace =
                            (BlockTableRecord)tr.GetObject(destMsId, OpenMode.ForRead);
                        foreach (ObjectId id in modelSpace)
                        {
                            Entity entity = tr.GetObject(id, OpenMode.ForWrite) as Entity;
                            if (entity != null)
                                entity.TransformBy(translation);
                        }
                        tr.Commit();
                    }

                    // 直接输出为 DXF 2007 格式
                    destDb.DxfOut(outPath, 16, DwgVersion.AC1021);
                }

                if (!File.Exists(outPath) || new FileInfo(outPath).Length == 0)
                {
                    TryDeletePartialFile(outPath);
                    errorMsg = "DXF 输出文件为空或未生成";
                    return null;
                }
                return outPath;
            }
            catch (System.Exception ex)
            {
                TryDeletePartialFile(outPath);
                errorMsg = ex.Message;
                return null;
            }
        }

        private static void TryDeletePartialFile(string path)
        {
            try
            {
                if (File.Exists(path)) File.Delete(path);
            }
            catch { }
        }

        // =========================================================================
        // 6. 1:1 外部图块插入（保留源图单位）
        // =========================================================================
        private void InsertExternalDrawing1To1(Database destDb, string filePath, Point3d insertWcs)
        {
            using (Database extDb = new Database(false, true))
            {
                if (filePath.EndsWith(".dxf", StringComparison.OrdinalIgnoreCase))
                    extDb.DxfIn(filePath, null);
                else
                    extDb.ReadDwgFile(filePath, FileOpenMode.OpenForReadAndAllShare, true, "");

                string blkName = Path.GetFileNameWithoutExtension(filePath);
                // 避免块名重复覆盖：原名被占用时循环尝试 原名_2、原名_3……
                using (Transaction tr = destDb.TransactionManager.StartTransaction())
                {
                    BlockTable bt = (BlockTable)tr.GetObject(destDb.BlockTableId, OpenMode.ForRead);
                    string baseBlkName = blkName;
                    int suffix = 2;
                    while (bt.Has(blkName))
                    {
                        blkName = $"{baseBlkName}_{suffix}";
                        suffix++;
                    }
                    tr.Commit();
                }

                ObjectId blkDefId = destDb.Insert(blkName, extDb, true);

                using (Transaction tr = destDb.TransactionManager.StartTransaction())
                {
                    BlockTableRecord curSpace = (BlockTableRecord)tr.GetObject(destDb.CurrentSpaceId, OpenMode.ForWrite);
                    using (BlockReference br = new BlockReference(insertWcs, blkDefId))
                    {
                        br.ScaleFactors = new Scale3d(1.0); // 严格 1:1 插入
                        curSpace.AppendEntity(br);
                        tr.AddNewlyCreatedDBObject(br, true);
                    }
                    tr.Commit();
                }
            }
        }

        // =========================================================================
        // 7. 瞬态图形预览管理（TransientManager，零数据库污染）
        // =========================================================================
        private void ShowPreviewTransients(List<DetailGroup> groups, List<Drawable> transients)
        {
            TransientManager tm = TransientManager.CurrentTransientManager;
            IntegerCollection viewNums = new IntegerCollection();
            Database db = AcadApp.DocumentManager.MdiActiveDocument.Database;
            double viewHeight = GetViewHeight();

            foreach (var g in groups)
            {
                double boxH = g.Bounds.MaxPoint.Y - g.Bounds.MinPoint.Y;
                double boxW = g.Bounds.MaxPoint.X - g.Bounds.MinPoint.X;
                double span = Math.Max(boxH, boxW);
                double pad = Math.Max(Math.Max(span * 0.03, viewHeight * 0.001), 1e-6);
                Point3d p1 = new Point3d(g.Bounds.MinPoint.X - pad, g.Bounds.MinPoint.Y - pad, 0);
                Point3d p2 = new Point3d(g.Bounds.MaxPoint.X + pad, g.Bounds.MinPoint.Y - pad, 0);
                Point3d p3 = new Point3d(g.Bounds.MaxPoint.X + pad, g.Bounds.MaxPoint.Y + pad, 0);
                Point3d p4 = new Point3d(g.Bounds.MinPoint.X - pad, g.Bounds.MaxPoint.Y + pad, 0);

                Polyline box = new Polyline(4);
                box.AddVertexAt(0, new Point2d(p1.X, p1.Y), 0, 0, 0);
                box.AddVertexAt(1, new Point2d(p2.X, p2.Y), 0, 0, 0);
                box.AddVertexAt(2, new Point2d(p3.X, p3.Y), 0, 0, 0);
                box.AddVertexAt(3, new Point2d(p4.X, p4.Y), 0, 0, 0);
                box.Closed = true;
                box.ColorIndex = 4; // 青色高亮边框

                boxH = p3.Y - p1.Y;
                boxW = p2.X - p1.X;
                double txtH = Math.Max(
                    Math.Max(viewHeight * 0.001, 1e-6),
                    Math.Min(boxH, boxW) / 20.0);

                DBText label = new DBText
                {
                    Position = new Point3d(p4.X, p4.Y + txtH * 0.4, 0),
                    Height = txtH,
                    TextString = $"[{g.Index}] {g.Name}",
                    ColorIndex = 2 // 黄色高亮预览图名
                };
                label.SetDatabaseDefaults(db);

                tm.AddTransient(box, TransientDrawingMode.DirectTopmost, 128, viewNums);
                tm.AddTransient(label, TransientDrawingMode.DirectTopmost, 128, viewNums);
                transients.Add(box);
                transients.Add(label);
            }
        }

        private static double GetViewHeight()
        {
            try
            {
                using (ViewTableRecord view = AcadApp.DocumentManager.MdiActiveDocument.Editor.GetCurrentView())
                {
                    return Math.Abs(view.Height);
                }
            }
            catch
            {
                return 0.0;
            }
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

        // =========================================================================
        // 8. 跨进程共享路径读写 (%APPDATA%\XZRK-Tuku\inbox.txt)
        // =========================================================================
        private string GetSharedConfigFile()
        {
            string appData = Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData);
            if (string.IsNullOrEmpty(appData))
                appData = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
            return Path.Combine(appData, "XZRK-Tuku", "inbox.txt");
        }

        private string ReadSharedInboxPath()
        {
            // 开发调试时可显式覆盖；正常运行以共享文件为准。
            string envPath = CleanSharedPath(Environment.GetEnvironmentVariable("XZRK_INBOX"));
            if (!string.IsNullOrEmpty(envPath)) return envPath;

            string cfg = GetSharedConfigFile();
            if (!File.Exists(cfg)) return null;

            try
            {
                byte[] bytes = File.ReadAllBytes(cfg);
                string line;
                bool isUtf8;
                try
                {
                    // 严格 UTF-8：遇到旧版 ANSI/GBK 文件立即转入兼容解码。
                    line = StrictUtf8Encoding.GetString(bytes);
                    isUtf8 = true;
                }
                catch (DecoderFallbackException)
                {
                    line = Encoding.GetEncoding(936).GetString(bytes);
                    isUtf8 = false;
                }

                line = CleanSharedPath(line);
                if (string.IsNullOrEmpty(line)) return null;

                // 旧版 ANSI/GBK 文件静默迁移为 UTF-8，供 Python 图库直接读取。
                if (!isUtf8)
                {
                    try
                    {
                        Directory.CreateDirectory(Path.GetDirectoryName(cfg));
                        File.WriteAllText(cfg, line + Environment.NewLine, SharedFileEncoding);
                    }
                    catch { }
                }
                return line;
            }
            catch
            {
                return null;
            }
        }

        private static string CleanSharedPath(string raw)
        {
            if (string.IsNullOrWhiteSpace(raw)) return null;

            // 兼容 BOM、首尾空白及用户手工添加的英文引号。
            string line = raw.Trim().Trim('\uFEFF').Trim();
            if (line.Length >= 2 && line[0] == '"' && line[line.Length - 1] == '"')
                line = line.Substring(1, line.Length - 2).Trim();

            return string.IsNullOrWhiteSpace(line) ? null : line;
        }

        private string SelectAndSaveInboxDirectory(Editor ed)
        {
            using (FolderBrowserDialog fbd = new FolderBrowserDialog())
            {
                fbd.Description = "请选择入库文件夹（选一次，以后自动记住）";
                fbd.ShowNewFolderButton = true;
                IntPtr mainWindowHandle = AcadApp.MainWindow.Handle;
                DialogResult dialogResult = mainWindowHandle == IntPtr.Zero
                    ? fbd.ShowDialog()
                    : fbd.ShowDialog(new AcadOwnerWindow(mainWindowHandle));
                if (dialogResult == DialogResult.OK && !string.IsNullOrWhiteSpace(fbd.SelectedPath))
                {
                    string selected = fbd.SelectedPath;
                    try
                    {
                        Directory.CreateDirectory(selected);
                    }
                    catch (System.Exception ex)
                    {
                        ed.WriteMessage($"\n[xzrk] 无法使用所选目录 ({ex.Message})。");
                        return null;
                    }

                    // 当前 CAD 进程立即生效。
                    Environment.SetEnvironmentVariable(
                        "XZRK_INBOX", selected, EnvironmentVariableTarget.Process);

                    // 共享文件用于 Python 图库等其他进程，统一写 UTF-8 无 BOM。
                    try
                    {
                        string cfg = GetSharedConfigFile();
                        Directory.CreateDirectory(Path.GetDirectoryName(cfg));
                        File.WriteAllText(cfg, selected + Environment.NewLine, SharedFileEncoding);
                    }
                    catch (System.Exception ex)
                    {
                        ed.WriteMessage($"\n[xzrk] 警告：共享路径写入失败 ({ex.Message})，本次 CAD 会话仍可使用。");
                    }

                    ed.WriteMessage($"\n[xzrk] 入库目录已设置为: {selected}");
                    return selected;
                }
            }
            ed.WriteMessage("\n[xzrk] 已取消，入库目录未更改。");
            return null;
        }

        private string EnsureInboxDirectory(Editor ed)
        {
            string dir = ReadSharedInboxPath();
            if (!string.IsNullOrEmpty(dir) && Directory.Exists(dir)) return dir;
            return SelectAndSaveInboxDirectory(ed);
        }

        private Extents3d? GetSelectionBounds(Database db, ObjectId[] ids)
        {
            Extents3d? total = null;
            using (Transaction tr = db.TransactionManager.StartTransaction())
            {
                foreach (ObjectId id in ids)
                {
                    if (tr.GetObject(id, OpenMode.ForRead) is Entity ent)
                    {
                        try
                        {
                            Extents3d ext = ent.GeometricExtents;
                            if (!IsUsableBounds(ext)) continue;
                            if (!total.HasValue) total = ext;
                            else
                            {
                                Extents3d cur = total.Value;
                                cur.AddExtents(ext);
                                if (IsUsableBounds(cur)) total = cur;
                            }
                        }
                        catch { }
                    }
                }
                tr.Commit();
            }
            return total;
        }
    }
}
