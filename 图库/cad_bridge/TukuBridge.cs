using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Net;
using System.Runtime.Serialization;
using System.Runtime.Serialization.Json;
using System.Text;
using System.Threading;
using Autodesk.AutoCAD.ApplicationServices;
using Autodesk.AutoCAD.Runtime;

[assembly: ExtensionApplication(typeof(TukuBridge.Plugin))]

namespace TukuBridge
{
    [DataContract]
    public sealed class InsertItem
    {
        [DataMember(Name = "path")]
        public string Path { get; set; }
        [DataMember(Name = "name")]
        public string Name { get; set; }
    }

    [DataContract]
    public sealed class InsertRequest
    {
        [DataMember(Name = "items")]
        public List<InsertItem> Items { get; set; }
        [DataMember(Name = "scale")]
        public double Scale { get; set; }
        [DataMember(Name = "rotation")]
        public double Rotation { get; set; }
    }

    public sealed class Plugin : IExtensionApplication
    {
        private const int Port = 18766;
        private static readonly string Prefix = "http://127.0.0.1:" + Port + "/";
        private static readonly string SharedDirectory = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData), "XZRK-Tuku");
        private static readonly string ConfigPath = Path.Combine(SharedDirectory, "bridge.json");
        private static readonly string PendingPath = Path.Combine(SharedDirectory, "pending-insert.json");
        private static HttpListener listener;
        private static Thread listenerThread;
        private static string token;

        public void Initialize()
        {
            try
            {
                Directory.CreateDirectory(SharedDirectory);
                token = Guid.NewGuid().ToString("N");
                listener = new HttpListener();
                listener.Prefixes.Add(Prefix);
                listener.Start();
                WriteConfig();
                listenerThread = new Thread(Listen);
                listenerThread.IsBackground = true;
                listenerThread.Name = "TukuBridge";
                listenerThread.Start();
                ConsumePending();
                WriteMessage("结构图库 CAD 插入插件已就绪。");
            }
            catch (System.Exception exception)
            {
                WriteMessage("结构图库插件启动失败：" + exception.Message);
            }
        }

        public void Terminate()
        {
            try
            {
                if (listener != null)
                {
                    listener.Stop();
                    listener.Close();
                }
                if (File.Exists(ConfigPath))
                    File.Delete(ConfigPath);
            }
            catch (System.Exception)
            {
            }
        }

        private static void Listen()
        {
            while (listener != null && listener.IsListening)
            {
                try
                {
                    HttpListenerContext context = listener.GetContext();
                    ThreadPool.QueueUserWorkItem(delegate { Handle(context); });
                }
                catch (System.Exception)
                {
                    if (listener == null || !listener.IsListening)
                        break;
                }
            }
        }

        private static void Handle(HttpListenerContext context)
        {
            try
            {
                if (context.Request.Headers["X-Tuku-Token"] != token)
                {
                    Respond(context, 403, "{\"ok\":false,\"error\":\"token\"}");
                    return;
                }
                if (context.Request.HttpMethod == "GET" && context.Request.Url.AbsolutePath == "/health")
                {
                    Respond(context, 200, "{\"ok\":true}");
                    return;
                }
                if (context.Request.HttpMethod != "POST" || context.Request.Url.AbsolutePath != "/insert")
                {
                    Respond(context, 404, "{\"ok\":false,\"error\":\"not found\"}");
                    return;
                }
                InsertRequest request;
                using (Stream input = context.Request.InputStream)
                    request = ReadRequest(input);
                string error = StartInsert(request);
                if (error == null)
                    Respond(context, 200, "{\"ok\":true}");
                else
                    Respond(context, 400, "{\"ok\":false,\"error\":" + Quote(error) + "}");
            }
            catch (System.Exception exception)
            {
                Respond(context, 500, "{\"ok\":false,\"error\":" + Quote(exception.Message) + "}");
            }
        }

        private static string StartInsert(InsertRequest request)
        {
            if (request == null || request.Items == null || request.Items.Count == 0)
                return "没有要插入的图块";
            if (double.IsNaN(request.Scale) || double.IsInfinity(request.Scale) || request.Scale <= 0)
                request.Scale = 1.0;
            if (double.IsNaN(request.Rotation) || double.IsInfinity(request.Rotation))
                request.Rotation = 0.0;
            Document document = Application.DocumentManager.MdiActiveDocument;
            if (document == null)
                return "请先打开一张图纸";
            StringBuilder expression = new StringBuilder("(progn ");
            foreach (InsertItem item in request.Items)
            {
                if (item == null || string.IsNullOrWhiteSpace(item.Path) || !File.Exists(item.Path))
                    return "图块文件不存在";
                string name = string.IsNullOrWhiteSpace(item.Name)
                    ? Path.GetFileNameWithoutExtension(item.Path) : item.Name;
                string scale = request.Scale.ToString("0.######", CultureInfo.InvariantCulture);
                string rotation = request.Rotation.ToString("0.######", CultureInfo.InvariantCulture);
                expression.Append("(command \"_.-INSERT\" \"")
                    .Append(Escape(name)).Append("=").Append(Escape(item.Path))
                    .Append("\" pause ").Append(scale).Append(" ").Append(scale)
                    .Append(" ").Append(rotation).Append(") ");
            }
            expression.Append("(princ)) ");
            try
            {
                document.SendStringToExecute(expression.ToString(), true, false, false);
                return null;
            }
            catch (System.Exception exception)
            {
                return "CAD 当前无法执行插入：" + exception.Message;
            }
        }

        private static InsertRequest ReadRequest(Stream stream)
        {
            DataContractJsonSerializer serializer = new DataContractJsonSerializer(typeof(InsertRequest));
            return (InsertRequest)serializer.ReadObject(stream);
        }

        private static void ConsumePending()
        {
            try
            {
                if (!File.Exists(PendingPath) ||
                    (DateTime.UtcNow - File.GetLastWriteTimeUtc(PendingPath)).TotalMinutes > 2)
                    return;
                using (FileStream stream = File.OpenRead(PendingPath))
                {
                    InsertRequest request = ReadRequest(stream);
                    string error = StartInsert(request);
                    if (error != null)
                        WriteMessage("结构图库插入失败：" + error);
                }
                File.Delete(PendingPath);
            }
            catch (System.Exception exception)
            {
                WriteMessage("结构图库读取待插入任务失败：" + exception.Message);
            }
        }

        private static void WriteConfig()
        {
            string json = "{\"port\":" + Port + ",\"pid\":" +
                System.Diagnostics.Process.GetCurrentProcess().Id + ",\"token\":\"" + token + "\"}";
            string temporary = ConfigPath + ".tmp";
            File.WriteAllText(temporary, json, new UTF8Encoding(false));
            if (File.Exists(ConfigPath))
                File.Delete(ConfigPath);
            File.Move(temporary, ConfigPath);
        }

        private static string Escape(string value)
        {
            return (value ?? "").Replace("\\", "/").Replace("\"", "")
                .Replace("\r", " ").Replace("\n", " ");
        }

        private static string Quote(string value)
        {
            return "\"" + Escape(value).Replace("\t", " ") + "\"";
        }

        private static void Respond(HttpListenerContext context, int status, string json)
        {
            try
            {
                byte[] bytes = Encoding.UTF8.GetBytes(json);
                context.Response.StatusCode = status;
                context.Response.ContentType = "application/json";
                context.Response.ContentLength64 = bytes.Length;
                context.Response.OutputStream.Write(bytes, 0, bytes.Length);
                context.Response.Close();
            }
            catch (System.Exception)
            {
            }
        }

        private static void WriteMessage(string message)
        {
            try
            {
                Document document = Application.DocumentManager.MdiActiveDocument;
                if (document != null)
                    document.Editor.WriteMessage("\n" + message + "\n");
            }
            catch (System.Exception)
            {
            }
        }
    }
}
