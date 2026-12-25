using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;
using System.Windows.Forms;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.EditorInput;
using Autodesk.AutoCAD.Geometry;
using AcadApp = Autodesk.AutoCAD.ApplicationServices.Application;

namespace MyToolBox
{
    // 兼容 AutoCAD 2014~2026（解决 AutoCAD 2026 .NET 8 下 MainWindow 不实现 IWin32Window 的 CS1503 问题）
    internal class AcadOwnerWindow : IWin32Window
    {
        public IntPtr Handle { get; }

        public AcadOwnerWindow()
        {
            try
            {
                Handle = AcadApp.MainWindow != null ? AcadApp.MainWindow.Handle : IntPtr.Zero;
            }
            catch
            {
                Handle = IntPtr.Zero;
            }
        }
    }

    public class DetailItem
    {
        public int Index { get; set; }
        public bool IsChecked { get; set; } = true;
        public string Name { get; set; }
        public bool HasExtractedTitle { get; set; }
        public bool HasGeometry { get; set; } = true;
        public string DetectMode { get; set; }
        public Extents3d Bounds { get; set; }
        public List<ObjectId> EntityIds { get; set; } = new List<ObjectId>();
        public Point3d BasePointWcs { get; set; }
        public bool IsManualBox { get; set; } = false;

        // 实时挂在图面上的可夹点拉伸范围框与中心编号图元 ID
        public ObjectId BoxEntityId { get; set; } = ObjectId.Null;
        public ObjectId LabelEntityId { get; set; } = ObjectId.Null;

        public double WidthMm => Math.Round(Bounds.MaxPoint.X - Bounds.MinPoint.X, 1);
        public double HeightMm => Math.Round(Bounds.MaxPoint.Y - Bounds.MinPoint.Y, 1);
    }

    public static class TukuConfig
    {
        public const double DefaultTolerance = 800.0;
        public const double BoxPadding = 50.0;
        public const string PreviewLayerName = "XZRK_PREVIEW";

        public static string GetSharedConfigFile()
        {
            string appData = Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData);
            if (string.IsNullOrEmpty(appData))
                appData = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
            return Path.Combine(appData, "XZRK-Tuku", "inbox.txt");
        }

        public static string ReadInboxPath()
        {
            string cfg = GetSharedConfigFile();
            if (!File.Exists(cfg)) return null;

            string line = File.ReadAllLines(cfg, Encoding.UTF8).FirstOrDefault()?.Trim();
            if (!string.IsNullOrEmpty(line) && Directory.Exists(line)) return line;

            line = File.ReadAllLines(cfg, Encoding.GetEncoding(0)).FirstOrDefault()?.Trim();
            return string.IsNullOrEmpty(line) ? null : line;
        }

        public static string SelectAndSaveInboxDirectory(Editor ed)
        {
            using (FolderBrowserDialog fbd = new FolderBrowserDialog())
            {
                fbd.Description = "请选择图库入库目录（设置一次，长期保存）";
                fbd.ShowNewFolderButton = true;
                AcadOwnerWindow owner = new AcadOwnerWindow();
                DialogResult dr = owner.Handle != IntPtr.Zero ? fbd.ShowDialog(owner) : fbd.ShowDialog();
                if (dr == DialogResult.OK && !string.IsNullOrWhiteSpace(fbd.SelectedPath))
                {
                    string selected = fbd.SelectedPath;
                    Directory.CreateDirectory(selected);
                    string cfg = GetSharedConfigFile();
                    Directory.CreateDirectory(Path.GetDirectoryName(cfg));
                    File.WriteAllText(cfg, selected + Environment.NewLine, new UTF8Encoding(false));
                    ed?.WriteMessage($"\n[xzrk] 入库目录已设置为: {selected}");
                    return selected;
                }
            }
            ed?.WriteMessage("\n[xzrk] 已取消目录设置。");
            return null;
        }

        public static string EnsureInboxDirectory(Editor ed)
        {
            string dir = ReadInboxPath();
            if (!string.IsNullOrEmpty(dir) && Directory.Exists(dir)) return dir;
            return SelectAndSaveInboxDirectory(ed);
        }

        public static void WriteMetaJson(string dxfPath, DetailItem item, string sourceDwgName, long? batchTimeUnix = null)
        {
            string jsonPath = Path.ChangeExtension(dxfPath, ".json");
            string safeTitle = EscapeJson(item.Name);
            string safeSource = EscapeJson(sourceDwgName);
            string safeFile = EscapeJson(Path.GetFileName(dxfPath));

            StringBuilder sb = new StringBuilder();
            sb.AppendLine("{");
            sb.AppendLine($"  \"detail_name\": \"{safeTitle}\",");
            sb.AppendLine($"  \"dxf_file\": \"{safeFile}\",");
            sb.AppendLine($"  \"has_extracted_title\": {(item.HasExtractedTitle ? "true" : "false")},");
            sb.AppendLine($"  \"detect_mode\": \"{EscapeJson(item.DetectMode)}\",");
            sb.AppendLine($"  \"source_dwg\": \"{safeSource}\",");
            sb.AppendLine($"  \"width_mm\": {item.WidthMm:F1},");
            sb.AppendLine($"  \"height_mm\": {item.HeightMm:F1},");
            sb.AppendLine($"  \"entity_count\": {item.EntityIds.Count},");
            sb.AppendLine($"  \"batch_index\": {item.Index},");
            if (batchTimeUnix.HasValue)
            {
                sb.AppendLine($"  \"batch_time\": {batchTimeUnix.Value},");
            }
            sb.AppendLine($"  \"units\": \"mm\",");
            sb.AppendLine($"  \"created_at\": \"{DateTime.Now:yyyy-MM-dd HH:mm:ss}\"");
            sb.AppendLine("}");

            string tmpPath = jsonPath + ".tmp";
            File.WriteAllText(tmpPath, sb.ToString(), new UTF8Encoding(false));
            if (File.Exists(jsonPath)) File.Delete(jsonPath);
            File.Move(tmpPath, jsonPath);
        }

        private static string EscapeJson(string s)
        {
            if (string.IsNullOrEmpty(s)) return "";
            return s.Replace("\\", "\\\\").Replace("\"", "\\\"").Replace("\r", "").Replace("\n", " ");
        }
    }
}
