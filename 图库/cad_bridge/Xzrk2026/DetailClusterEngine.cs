using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;

namespace MyToolBox
{
    public static class DetailClusterEngine
    {
        private class RawNode
        {
            public ObjectId Id { get; set; }
            public Extents3d Bounds { get; set; }
            public bool IsBlock { get; set; }
            public bool IsClosedFrame { get; set; }
            public Point3d BlockPos { get; set; }
            public double Width => Math.Max(0, Bounds.MaxPoint.X - Bounds.MinPoint.X);
            public double Height => Math.Max(0, Bounds.MaxPoint.Y - Bounds.MinPoint.Y);
            public double Area => Width * Height;
        }

        public static string ExtractSingleTitle(Database db, ObjectId[] ids, out bool hasTitle)
        {
            using (Transaction tr = db.TransactionManager.StartTransaction())
            {
                string title = ExtractDetailTitle(tr, ids.ToList());
                tr.Commit();
                if (!string.IsNullOrEmpty(title))
                {
                    hasTitle = true;
                    return title;
                }
                hasTitle = false;
                return "XZRK" + DateTime.Now.ToString("yyyyMMddHHmmss");
            }
        }

        public static void RecalculateItemByCustomBox(
            Database db,
            ObjectId[] candidateIds,
            HashSet<ObjectId> excludedPreviewIds,
            DetailItem item,
            Extents3d customBox,
            bool snapBoundsToEntities)
        {
            List<ObjectId> matchedIds = new List<ObjectId>();
            Extents3d? exactBounds = null;
            Point3d? blockBase = null;
            int blockCount = 0;

            using (Transaction tr = db.TransactionManager.StartTransaction())
            {
                foreach (ObjectId id in candidateIds)
                {
                    if (!id.IsValid || id.IsErased) continue;
                    if (excludedPreviewIds != null && excludedPreviewIds.Contains(id)) continue;
                    if (!(tr.GetObject(id, OpenMode.ForRead) is Entity ent)) continue;
                    if (!TryGetValidExtents(ent, out Extents3d ext)) continue;

                    Point3d center = new Point3d(
                        (ext.MinPoint.X + ext.MaxPoint.X) * 0.5,
                        (ext.MinPoint.Y + ext.MaxPoint.Y) * 0.5,
                        0.0);

                    bool centerInBox = center.X >= customBox.MinPoint.X && center.X <= customBox.MaxPoint.X &&
                                       center.Y >= customBox.MinPoint.Y && center.Y <= customBox.MaxPoint.Y;

                    if (centerInBox || IsStrictlyInside2D(customBox, ext, 25.0))
                    {
                        matchedIds.Add(id);
                        if (!exactBounds.HasValue) exactBounds = ext;
                        else
                        {
                            Extents3d cur = exactBounds.Value;
                            cur.AddExtents(ext);
                            exactBounds = cur;
                        }

                        if (ent is BlockReference br)
                        {
                            blockCount++;
                            blockBase = br.Position;
                        }
                    }
                }

                item.EntityIds = matchedIds;
                item.IsManualBox = true;

                if (exactBounds.HasValue && matchedIds.Count > 0)
                {
                    item.HasGeometry = true;
                    item.DetectMode = "边界微调";
                    item.Bounds = snapBoundsToEntities ? exactBounds.Value : customBox;
                    item.BasePointWcs = (blockCount == 1 && blockBase.HasValue) ? blockBase.Value : exactBounds.Value.MinPoint;
                    string extracted = ExtractDetailTitle(tr, matchedIds);
                    if (!string.IsNullOrEmpty(extracted))
                    {
                        item.Name = extracted;
                        item.HasExtractedTitle = true;
                    }
                }
                else
                {
                    // 修复：框内无有效几何图元时标记 HasGeometry = false 并自动取消勾选，避免导出空 DXF
                    item.HasGeometry = false;
                    item.IsChecked = false;
                    item.DetectMode = "空范围";
                    item.Bounds = customBox;
                    item.BasePointWcs = customBox.MinPoint;
                }

                tr.Commit();
            }
        }

        public static List<DetailItem> AnalyzeAndCluster(Database db, ObjectId[] ids, double tol)
        {
            List<RawNode> nodes = new List<RawNode>();

            using (Transaction tr = db.TransactionManager.StartTransaction())
            {
                foreach (ObjectId id in ids)
                {
                    if (!id.IsValid || id.IsErased) continue;
                    if (!(tr.GetObject(id, OpenMode.ForRead) is Entity ent)) continue;
                    if (!TryGetValidExtents(ent, out Extents3d ext)) continue;

                    bool isBlk = ent is BlockReference;
                    bool isFrame = false;
                    if (ent is Polyline pl && pl.Closed && pl.NumberOfVertices >= 4 && pl.NumberOfVertices <= 8)
                    {
                        isFrame = true;
                    }

                    nodes.Add(new RawNode
                    {
                        Id = id,
                        Bounds = ext,
                        IsBlock = isBlk,
                        IsClosedFrame = isFrame,
                        BlockPos = isBlk ? ((BlockReference)ent).Position : ext.MinPoint
                    });
                }

                if (nodes.Count == 0)
                {
                    tr.Commit();
                    return new List<DetailItem>();
                }

                double maxArea = nodes.Max(n => n.Area);
                List<RawNode> containers = nodes
                    .Where(n => (n.IsBlock || n.IsClosedFrame) && n.Area > Math.Max(40000.0, maxArea * 0.05))
                    .OrderBy(n => n.Area)
                    .ToList();

                List<RawNode> validContainers = new List<RawNode>();
                foreach (var c in containers)
                {
                    int enclosedChildren = validContainers.Count(vc => IsStrictlyInside2D(c.Bounds, vc.Bounds, 50.0));
                    if (enclosedChildren >= 2)
                    {
                        continue;
                    }
                    if (enclosedChildren == 1)
                    {
                        var child = validContainers.First(vc => IsStrictlyInside2D(c.Bounds, vc.Bounds, 50.0));
                        if (child.Area < c.Area * 0.18)
                        {
                            validContainers.Remove(child);
                            validContainers.Add(c);
                        }
                        continue;
                    }

                    validContainers.Add(c);
                }

                List<DetailItem> groups = new List<DetailItem>();
                HashSet<ObjectId> assigned = new HashSet<ObjectId>();

                foreach (var vc in validContainers)
                {
                    assigned.Add(vc.Id);
                }

                foreach (var vc in validContainers)
                {
                    DetailItem item = new DetailItem
                    {
                        Bounds = vc.Bounds,
                        BasePointWcs = vc.IsBlock ? vc.BlockPos : vc.Bounds.MinPoint,
                        DetectMode = vc.IsBlock ? "大样图块" : "图框边界"
                    };
                    item.EntityIds.Add(vc.Id);
                    groups.Add(item);
                }

                foreach (var node in nodes)
                {
                    if (assigned.Contains(node.Id)) continue;

                    int ownerIdx = -1;
                    double minContainerArea = double.MaxValue;
                    for (int i = 0; i < validContainers.Count; i++)
                    {
                        var vc = validContainers[i];
                        if (IsStrictlyInside2D(vc.Bounds, node.Bounds, 30.0))
                        {
                            if (vc.Area < minContainerArea)
                            {
                                minContainerArea = vc.Area;
                                ownerIdx = i;
                            }
                        }
                    }

                    if (ownerIdx < 0 && node.Height < 1200.0)
                    {
                        double bestGap = double.MaxValue;
                        double maxTitleReach = Math.Min(tol, 600.0);
                        for (int i = 0; i < validContainers.Count; i++)
                        {
                            var vc = validContainers[i];
                            if (IsTitleBelowAttached(vc.Bounds, node.Bounds, maxTitleReach, out double gap))
                            {
                                bool blockedByOther = false;
                                for (int j = 0; j < validContainers.Count; j++)
                                {
                                    if (i == j) continue;
                                    if (IsStrictlyInside2D(validContainers[j].Bounds, node.Bounds, 50.0) ||
                                        BoxesIntersect2D(validContainers[j].Bounds, node.Bounds, 20.0))
                                    {
                                        blockedByOther = true;
                                        break;
                                    }
                                }

                                if (!blockedByOther && gap < bestGap)
                                {
                                    bestGap = gap;
                                    ownerIdx = i;
                                }
                            }
                        }
                    }

                    if (ownerIdx >= 0)
                    {
                        DetailItem targetGroup = groups[ownerIdx];
                        targetGroup.EntityIds.Add(node.Id);
                        assigned.Add(node.Id);
                        Extents3d combined = targetGroup.Bounds;
                        combined.AddExtents(node.Bounds);
                        targetGroup.Bounds = combined;
                        if (!validContainers[ownerIdx].IsBlock)
                            targetGroup.BasePointWcs = combined.MinPoint;
                    }
                }

                List<DetailItem> looseGroups = nodes
                    .Where(n => !assigned.Contains(n.Id))
                    .Select(n => new DetailItem
                    {
                        Bounds = n.Bounds,
                        EntityIds = new List<ObjectId> { n.Id },
                        BasePointWcs = n.IsBlock ? n.BlockPos : n.Bounds.MinPoint,
                        DetectMode = n.IsBlock ? "独立图块" : "散线聚类"
                    })
                    .ToList();

                bool changed = true;
                while (changed)
                {
                    changed = false;
                    for (int i = 0; i < looseGroups.Count; i++)
                    {
                        for (int j = i + 1; j < looseGroups.Count; j++)
                        {
                            if (IsOverlappingOrTitleBelow(looseGroups[i].Bounds, looseGroups[j].Bounds, tol))
                            {
                                Extents3d testUnion = looseGroups[i].Bounds;
                                testUnion.AddExtents(looseGroups[j].Bounds);
                                bool swallowsContainer = validContainers.Any(vc => IsStrictlyInside2D(testUnion, vc.Bounds, -50.0));
                                if (swallowsContainer) continue;

                                looseGroups[i].EntityIds.AddRange(looseGroups[j].EntityIds);
                                looseGroups[i].Bounds = testUnion;
                                looseGroups[i].BasePointWcs = testUnion.MinPoint;
                                looseGroups[i].DetectMode = "散线聚类";
                                looseGroups.RemoveAt(j);
                                changed = true;
                                break;
                            }
                        }
                        if (changed) break;
                    }
                }

                groups.AddRange(looseGroups);
                ResolveMutualEnclosure(groups);

                // 先行后列（自上到下按行聚类），同行内从左到右排序
                groups = SortRowMajor(groups);

                string tsPrefix = "XZRK" + DateTime.Now.ToString("yyyyMMddHHmmss");
                for (int i = 0; i < groups.Count; i++)
                {
                    groups[i].Index = i + 1;
                    groups[i].IsChecked = true;
                    groups[i].HasGeometry = groups[i].EntityIds.Count > 0;
                    string extracted = ExtractDetailTitle(tr, groups[i].EntityIds);
                    if (!string.IsNullOrEmpty(extracted))
                    {
                        groups[i].Name = extracted;
                        groups[i].HasExtractedTitle = true;
                    }
                    else
                    {
                        groups[i].Name = $"{tsPrefix}_{i + 1}";
                        groups[i].HasExtractedTitle = false;
                    }
                }

                tr.Commit();
                return groups;
            }
        }

        /// <summary>
        /// 按“先行后列（自上而下）、同行内从左到右”排序。
        /// 使用与图元尺寸自适应的 Y 区间重叠 + X 不重叠规则聚类行，避免固定阈值（如 1500mm）导致的串行/按列排序。
        /// </summary>
        public static List<DetailItem> SortRowMajor(List<DetailItem> groups)
        {
            if (groups == null || groups.Count <= 1)
                return groups ?? new List<DetailItem>();

            static (double MinY, double MaxY, double CenterY, double Height, double MinX, double MaxX, double Width) Metrics(DetailItem g)
            {
                double minY = g.Bounds.MinPoint.Y;
                double maxY = g.Bounds.MaxPoint.Y;
                double height = Math.Max(1.0, maxY - minY);
                double centerY = (minY + maxY) * 0.5;
                double minX = g.Bounds.MinPoint.X;
                double maxX = g.Bounds.MaxPoint.X;
                double width = Math.Max(1.0, maxX - minX);
                return (minY, maxY, centerY, height, minX, maxX, width);
            }

            var ordered = groups
                .OrderByDescending(g => Metrics(g).CenterY)
                .ThenBy(g => Metrics(g).MinX)
                .ToList();

            List<List<DetailItem>> rows = new List<List<DetailItem>>();

            foreach (var g in ordered)
            {
                var gm = Metrics(g);
                int bestRowIdx = -1;
                double bestCenterDiff = double.MaxValue;

                for (int r = 0; r < rows.Count; r++)
                {
                    var row = rows[r];
                    double avgMinY = row.Average(x => Metrics(x).MinY);
                    double avgMaxY = row.Average(x => Metrics(x).MaxY);
                    double avgCenterY = (avgMinY + avgMaxY) * 0.5;
                    double avgH = Math.Max(1.0, avgMaxY - avgMinY);

                    double overlapY = Math.Min(avgMaxY, gm.MaxY) - Math.Max(avgMinY, gm.MinY);
                    double minH = Math.Min(avgH, gm.Height);
                    double centerDiff = Math.Abs(gm.CenterY - avgCenterY);
                    bool yCompatible = (overlapY >= minH * 0.30) || (centerDiff <= minH * 0.40);
                    if (!yCompatible) continue;

                    bool xConflict = false;
                    foreach (var existing in row)
                    {
                        var em = Metrics(existing);
                        double overlapX = Math.Min(em.MaxX, gm.MaxX) - Math.Max(em.MinX, gm.MinX);
                        if (overlapX >= Math.Min(em.Width, gm.Width) * 0.35)
                        {
                            xConflict = true;
                            break;
                        }
                    }
                    if (xConflict) continue;

                    if (centerDiff < bestCenterDiff)
                    {
                        bestCenterDiff = centerDiff;
                        bestRowIdx = r;
                    }
                }

                if (bestRowIdx >= 0)
                {
                    rows[bestRowIdx].Add(g);
                }
                else
                {
                    rows.Add(new List<DetailItem> { g });
                }
            }

            return rows
                .OrderByDescending(row => row.Average(x => Metrics(x).CenterY))
                .SelectMany(row => row
                    .OrderBy(x => Metrics(x).MinX)
                    .ThenByDescending(x => Metrics(x).CenterY))
                .ToList();
        }

        private static void ResolveMutualEnclosure(List<DetailItem> groups)
        {
            for (int i = 0; i < groups.Count; i++)
            {
                for (int j = 0; j < groups.Count; j++)
                {
                    if (i == j) continue;
                    if (IsStrictlyInside2D(groups[i].Bounds, groups[j].Bounds, 80.0))
                    {
                        if (groups[i].EntityIds.Count == 1)
                        {
                            groups.RemoveAt(i);
                            i--;
                            break;
                        }
                    }
                }
            }
        }

        private static bool IsStrictlyInside2D(Extents3d outer, Extents3d inner, double margin)
        {
            return inner.MinPoint.X >= outer.MinPoint.X - margin &&
                   inner.MaxPoint.X <= outer.MaxPoint.X + margin &&
                   inner.MinPoint.Y >= outer.MinPoint.Y - margin &&
                   inner.MaxPoint.Y <= outer.MaxPoint.Y + margin;
        }

        private static bool BoxesIntersect2D(Extents3d b1, Extents3d b2, double tol)
        {
            return !(b1.MinPoint.X - tol > b2.MaxPoint.X ||
                     b1.MaxPoint.X + tol < b2.MinPoint.X ||
                     b1.MinPoint.Y - tol > b2.MaxPoint.Y ||
                     b1.MaxPoint.Y + tol < b2.MinPoint.Y);
        }

        private static bool IsTitleBelowAttached(Extents3d mainBox, Extents3d subBox, double verticalReach, out double gap)
        {
            gap = mainBox.MinPoint.Y - subBox.MaxPoint.Y;
            bool xOverlap = !(subBox.MaxPoint.X < mainBox.MinPoint.X - 50.0 ||
                              subBox.MinPoint.X > mainBox.MaxPoint.X + 50.0);
            return xOverlap && gap >= -30.0 && gap <= verticalReach;
        }

        private static bool IsOverlappingOrTitleBelow(Extents3d b1, Extents3d b2, double tol)
        {
            if (BoxesIntersect2D(b1, b2, tol)) return true;
            double titleReach = Math.Min(tol, 600.0);
            return IsTitleBelowAttached(b1, b2, titleReach, out _) || IsTitleBelowAttached(b2, b1, titleReach, out _);
        }

        private static string ExtractDetailTitle(Transaction tr, List<ObjectId> ids)
        {
            List<(string Text, double Height, double Y, int Priority)> candidates = new List<(string, double, double, int)>();

            foreach (ObjectId id in ids)
            {
                if (!id.IsValid || id.IsErased) continue;
                if (tr.GetObject(id, OpenMode.ForRead) is Entity ent)
                {
                    CollectTextsRecursive(tr, ent, Matrix3d.Identity, 0, candidates);
                }
            }

            string bestName = null;
            double bestScore = double.MinValue;

            foreach (var c in candidates)
            {
                string cleaned = CleanFileName(c.Text);
                if (cleaned.Length >= 2 &&
                    !double.TryParse(cleaned, out _) &&
                    !Regex.IsMatch(cleaned, @"^[±\+\-]?\d+(\.\d+)?$") &&
                    !Regex.IsMatch(cleaned, @"^[A-Za-z]?\d+[@/]\d+"))
                {
                    double score = c.Priority * 1000.0 + (c.Height > 0 ? c.Height : 3.5) * 100.0 - c.Y * 0.01;
                    if (score > bestScore)
                    {
                        bestScore = score;
                        bestName = cleaned;
                    }
                }
            }

            return bestName;
        }

        private static void CollectTextsRecursive(Transaction tr, Entity ent, Matrix3d parentTransform, int depth, List<(string Text, double Height, double Y, int Priority)> results)
        {
            if (depth > 5) return;
            double scale = parentTransform.GetScale();
            if (scale <= 1e-6) scale = 1.0;

            if (ent is DBText dbText)
            {
                Point3d wcsPos = dbText.Position.TransformBy(parentTransform);
                results.Add((dbText.TextString, dbText.Height * scale, wcsPos.Y, 2));
            }
            else if (ent is MText mText)
            {
                Point3d wcsPos = mText.Location.TransformBy(parentTransform);
                results.Add((mText.Text, mText.TextHeight * scale, wcsPos.Y, 2));
            }
            else if (ent is BlockReference br)
            {
                foreach (ObjectId attId in br.AttributeCollection)
                {
                    if (tr.GetObject(attId, OpenMode.ForRead) is AttributeReference attRef)
                    {
                        Point3d wcsPos = attRef.Position.TransformBy(parentTransform);
                        results.Add((attRef.TextString, attRef.Height * scale, wcsPos.Y, 3));
                    }
                }

                Matrix3d combined = parentTransform * br.BlockTransform;
                ObjectId btrId = br.IsDynamicBlock ? br.DynamicBlockTableRecord : br.BlockTableRecord;
                if (btrId.IsValid && tr.GetObject(btrId, OpenMode.ForRead) is BlockTableRecord btr)
                {
                    foreach (ObjectId subId in btr)
                    {
                        if (tr.GetObject(subId, OpenMode.ForRead) is Entity subEnt && !(subEnt is AttributeDefinition))
                        {
                            CollectTextsRecursive(tr, subEnt, combined, depth + 1, results);
                        }
                    }

                    string effName = btr.Name;
                    if (!string.IsNullOrEmpty(effName) && !effName.StartsWith("*") && !effName.StartsWith("A$C", StringComparison.OrdinalIgnoreCase))
                    {
                        results.Add((effName, 1.0, br.Position.TransformBy(parentTransform).Y, 1));
                    }
                }
            }
        }

        public static string CleanFileName(string raw)
        {
            if (string.IsNullOrWhiteSpace(raw)) return string.Empty;
            string s = Regex.Replace(raw, @"\\[fFhHwWcCaApPqQtT][^;]*;", "");
            s = s.Replace("\\P", " ").Replace("\r", " ").Replace("\n", " ");
            foreach (char invalid in Path.GetInvalidFileNameChars())
            {
                s = s.Replace(invalid.ToString(), "");
            }
            s = s.Trim(' ', '.', '-');
            if (s.Length > 45) s = s.Substring(0, 45);
            return s;
        }

        public static bool TryGetValidExtents(Entity ent, out Extents3d bounds)
        {
            bounds = default;
            if (ent is Xline || ent is Ray) return false;
            try
            {
                bounds = ent.GeometricExtents;
                if (double.IsNaN(bounds.MinPoint.X) || Math.Abs(bounds.MinPoint.X) > 1e8 || Math.Abs(bounds.MaxPoint.X) > 1e8)
                    return false;
                return true;
            }
            catch
            {
                return false;
            }
        }
    }
}
