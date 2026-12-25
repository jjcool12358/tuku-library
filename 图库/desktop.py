"""窗口版入口：独立桌面窗口（WebView2），界面复用浏览器版的 web/index.html。

与浏览器版（app.py）并列：
- 双击 结构图库.exe（打包后入口是本文件）→ 独立窗口，无地址栏/标签页。
- 后台线程起同一个 Flask 服务（app.run），主线程交给原生窗口。
- 单实例：端口已占用说明已有一个在跑，激活它的窗口后退出；若找不到窗口则补开浏览器。
- 窗口大小/位置记忆：存 data/config.json 的 window 字段。
- 降级：pywebview / WebView2 不可用，或命令行带 --browser，回退成开浏览器。
- 任何启动异常都会写入日志并弹出可见提示框，避免 windowed 模式静默闪退。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import sys
import tempfile
import time
import traceback
import urllib.request
from pathlib import Path

WINDOW_TITLE = "结构图库"


def _alert(msg: str, title: str = WINDOW_TITLE) -> None:
    """在 windowed（无控制台）模式下用原生提示框告知用户错误原因。"""
    try:
        ctypes.windll.user32.MessageBoxW(0, str(msg), str(title), 0x30)
    except Exception:  # noqa: BLE001
        pass


def _unblock_tree(root: Path) -> None:
    """在加载任何 .NET/pythonnet/WebView2 程序集前，解除内置 DLL 的下载标记（Zone.Identifier）。"""
    if os.name != "nt":
        return
    try:
        fn = ctypes.windll.kernel32.DeleteFileW
        fn.argtypes = [wintypes.LPCWSTR]
        fn.restype = wintypes.BOOL
    except Exception:  # noqa: BLE001
        return
    for sub in ("_internal", "插件"):
        d = root / sub
        if not d.is_dir():
            continue
        try:
            for dll in d.rglob("*.dll"):
                try:
                    fn(f"{dll}:Zone.Identifier")
                except OSError:
                    continue
        except OSError:
            continue


def _exe_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _write_crash_log(tb: str) -> str:
    """写入崩溃日志，优先放 exe 旁 data/server.log，不可写则落到临时目录。"""
    targets = [
        _exe_dir() / "data" / "server.log",
        Path(tempfile.gettempdir()) / "tuku_crash.log",
    ]
    for path in targets:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] STARTUP ERROR\n{tb}\n")
            return str(path)
        except OSError:
            continue
    return "（无法写入日志文件）"


def _url(server) -> str:
    """当前端口对应的地址（端口可能因旧实例占位而换过，不能提前算死）。"""
    return f"http://127.0.0.1:{server.PORT}"


# ---------------- 窗口几何记忆 ----------------

def _load_geometry(config) -> dict:
    cfg = config.load_config()
    g = cfg.get("window") or {}
    return {
        "width": int(g.get("width") or 1280),
        "height": int(g.get("height") or 800),
        "x": g.get("x"),
        "y": g.get("y"),
    }


def _save_geometry(config, window) -> None:
    try:
        cfg = config.load_config()
        cfg["window"] = {
            "width": int(window.width),
            "height": int(window.height),
            "x": int(window.x),
            "y": int(window.y),
        }
        config.save_config(cfg)
    except Exception as e:  # noqa: BLE001
        print(f"[desktop] 保存窗口尺寸失败: {e}", flush=True)


# ---------------- 单实例：激活已有窗口 ----------------

def _activate_existing_window() -> bool:
    """端口被占用时，找到已有的图库窗口提到前台。成功与否都返回（尽力而为）。"""
    try:
        import win32gui
    except ImportError:
        return False
    sw_restore = 9
    found: list[int] = []

    def cb(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return
        title = win32gui.GetWindowText(hwnd) or ""
        if title.startswith(WINDOW_TITLE):
            found.append(hwnd)

    try:
        win32gui.EnumWindows(cb, None)
        if found:
            hwnd = found[0]
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, sw_restore)
            win32gui.SetForegroundWindow(hwnd)
            return True
    except Exception as e:  # noqa: BLE001
        print(f"[desktop] 激活已有窗口失败: {e}", flush=True)
    return False


# ---------------- 降级：开浏览器 ----------------

def _fallback_browser(server) -> None:
    """降级成浏览器版：已有能用的图库就开它的页面，否则自己起一个。"""
    print("[desktop] 降级为浏览器模式", flush=True)
    action, port, info = server.locate()
    if action == "full":
        msg = "端口 8766~8785 均被占用，请先关闭多余的图库进程后再试。"
        print(f"[desktop] {msg}", flush=True)
        _alert(msg)
        return
    if action == "broken":
        msg = f"图库正在后台会话（PID {info.get('pid', '?')}）运行，请先在任务管理器结束该进程后重新打开。"
        print(f"[desktop] {msg}", flush=True)
        _alert(msg)
        return
    server.PORT = port
    if action == "open":
        import webbrowser

        webbrowser.open(_url(server))
        return
    if server.init_services():
        import threading
        import webbrowser

        threading.Thread(
            target=lambda: (time.sleep(1.0), webbrowser.open(_url(server))),
            daemon=True,
        ).start()
        server.run_server()  # 阻塞，保持进程


def _wait_server_ready(server, timeout: float = 10.0) -> bool:
    """等 Flask 真正能接受连接再开窗口，避免白屏。"""
    import socket

    deadline = time.time() + timeout
    while time.time() < deadline:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.5)
        try:
            if s.connect_ex(("127.0.0.1", server.PORT)) == 0:
                return True
        finally:
            s.close()
        time.sleep(0.15)
    return False


def _run_smoke(server) -> int:
    """自动化冒烟测试：校验核心依赖、Flask 服务与 /api/health。"""
    import core.thumb  # noqa: F401
    import webview  # noqa: F401

    action, port, _info = server.locate()
    if action == "full":
        print("SMOKE_FAIL: no free port", flush=True)
        return 2
    if action == "open":
        server.PORT = port
    else:
        server.PORT = port
        if not server.init_services():
            print("SMOKE_FAIL: init_services failed", flush=True)
            return 3
        server.start_server_background()
    if not _wait_server_ready(server, timeout=10.0):
        print("SMOKE_FAIL: server not ready", flush=True)
        return 4
    with urllib.request.urlopen(f"{_url(server)}/api/health", timeout=5.0) as resp:
        body = json.loads(resp.read().decode("utf-8"))
        if resp.status != 200 or not body.get("ok"):
            print(f"SMOKE_FAIL: bad health response {body}", flush=True)
            return 5
    print("SMOKE_OK", flush=True)
    return 0


def _run_main() -> int:
    is_smoke = "--smoke" in sys.argv
    exe_dir = _exe_dir()
    _unblock_tree(exe_dir)
    if getattr(sys, "frozen", False):
        index_html = exe_dir / "web" / "index.html"
        if not index_html.is_file():
            msg = (
                "未找到界面文件（web/index.html）。\n"
                "请先将压缩包完整解压到文件夹中，再双击「结构图库.exe」运行！"
            )
            _write_crash_log(msg)
            if not is_smoke:
                _alert(msg)
            return 1

    import app as server
    from core import config

    server._redirect_stdout_to_log()

    if is_smoke:
        return _run_smoke(server)

    if "--browser" in sys.argv:
        _fallback_browser(server)
        return 0

    action, port, info = server.locate()
    if action == "full":
        msg = "端口 8766~8785 均被占用，请先关闭多余的图库进程后再试。"
        print(f"[desktop] {msg}", flush=True)
        _alert(msg)
        return 2
    if action == "broken":
        msg = (
            f"图库正在后台会话（PID {info.get('pid', '?')}）运行，无法操作 CAD。\n"
            "请先在任务管理器结束该进程后重新打开。"
        )
        print(f"[desktop] {msg}", flush=True)
        _alert(msg)
        return 2
    if action == "open":
        server.PORT = port
        print(f"[desktop] 已有实例在运行（{port}），激活其窗口。", flush=True)
        if not _activate_existing_window():
            import webbrowser

            webbrowser.open(_url(server))
        return 0
    if port != server.PORT:
        print(f"[desktop] 原端口被不能用的实例占着，改用 {port} 启动。", flush=True)
        server.PORT = port

    try:
        import webview
    except Exception as e:  # noqa: BLE001
        print(f"[desktop] 无法加载窗口组件（{e}），降级浏览器。", flush=True)
        _fallback_browser(server)
        return 0

    if not server.init_services():
        if not _activate_existing_window():
            import webbrowser

            webbrowser.open(_url(server))
        return 0
    flask_thread = server.start_server_background()
    if not _wait_server_ready(server):
        print("[desktop] 服务未就绪，降级浏览器。", flush=True)
        import webbrowser

        webbrowser.open(_url(server))
        flask_thread.join()
        return 0

    g = _load_geometry(config)
    try:
        window = webview.create_window(
            WINDOW_TITLE, _url(server),
            width=g["width"], height=g["height"],
            x=g["x"], y=g["y"],
            min_size=(900, 600),
        )

        def _on_closing():
            _save_geometry(config, window)

        window.events.closing += _on_closing
        webview.start()  # 阻塞到窗口关闭
    except Exception as e:  # noqa: BLE001
        print(f"[desktop] 窗口启动失败（{e}），降级浏览器。", flush=True)
        import webbrowser

        webbrowser.open(_url(server))
        flask_thread.join()
    return 0


def main() -> None:
    try:
        code = _run_main()
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc()
        log_path = _write_crash_log(tb)
        if "--smoke" not in sys.argv:
            _alert(f"结构图库启动失败：\n{type(e).__name__}: {e}\n\n详细日志：{log_path}")
        raise SystemExit(1)
    if code:
        raise SystemExit(code)


if __name__ == "__main__":
    main()
