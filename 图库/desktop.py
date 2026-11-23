"""窗口版入口：独立桌面窗口（WebView2），界面复用浏览器版的 web/index.html。

与浏览器版（app.py）并列：
- 双击 结构图库.exe（打包后入口是本文件）→ 独立窗口，无地址栏/标签页。
- 后台线程起同一个 Flask 服务（app.run），主线程交给原生窗口。
- 单实例：端口已占用说明已有一个在跑，激活它的窗口后退出。
- 窗口大小/位置记忆：存 data/config.json 的 window 字段。
- 降级：pywebview / WebView2 不可用，或命令行带 --browser，回退成开浏览器。

设计约束：主线程必须跑 webview.start()（GUI 事件循环只能在主线程），
所以 Flask 放后台线程。
"""
from __future__ import annotations

import sys
import time

import app as server
from core import config

WINDOW_TITLE = "结构图库"
URL = f"http://127.0.0.1:{server.PORT}"


# ---------------- 窗口几何记忆 ----------------

def _load_geometry() -> dict:
    cfg = config.load_config()
    g = cfg.get("window") or {}
    return {
        "width": int(g.get("width") or 1280),
        "height": int(g.get("height") or 800),
        "x": g.get("x"),
        "y": g.get("y"),
    }


def _save_geometry(window) -> None:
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
        import win32con
        import win32gui
    except ImportError:
        return False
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
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            win32gui.SetForegroundWindow(hwnd)
            return True
    except Exception as e:  # noqa: BLE001
        print(f"[desktop] 激活已有窗口失败: {e}", flush=True)
    return False


# ---------------- 降级：开浏览器 ----------------

def _fallback_browser() -> None:
    """走回浏览器版的行为：起服务（若未起）+ 开浏览器，并保持进程存活。"""
    print("[desktop] 降级为浏览器模式", flush=True)
    if server.init_services():
        import webbrowser
        import threading

        threading.Thread(
            target=lambda: (time.sleep(1.0), webbrowser.open(URL)),
            daemon=True,
        ).start()
        server.run_server()  # 阻塞，保持进程
    else:
        # 已有实例在跑，直接开浏览器指向它
        import webbrowser
        webbrowser.open(URL)


def _wait_server_ready(timeout: float = 10.0) -> bool:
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


def main() -> None:
    server._redirect_stdout_to_log()

    if "--browser" in sys.argv:
        _fallback_browser()
        return

    # 单实例：端口已占用 → 已有一个在跑，激活它的窗口后退出
    if server._port_in_use(server.PORT):
        print("[desktop] 已有实例在运行，激活其窗口。", flush=True)
        _activate_existing_window()
        return

    # pywebview 不可用则降级
    try:
        import webview
    except Exception as e:  # noqa: BLE001
        print(f"[desktop] 无法加载窗口组件（{e}），降级浏览器。", flush=True)
        _fallback_browser()
        return

    # 起服务（后台线程）→ 等就绪 → 开窗口（主线程）
    if not server.init_services():
        _activate_existing_window()
        return
    server.start_server_background()
    if not _wait_server_ready():
        print("[desktop] 服务未就绪，降级浏览器。", flush=True)
        import webbrowser
        webbrowser.open(URL)
        server.run_server()
        return

    g = _load_geometry()
    try:
        window = webview.create_window(
            WINDOW_TITLE, URL,
            width=g["width"], height=g["height"],
            x=g["x"], y=g["y"],
            min_size=(900, 600),
        )

        def _on_closing():
            _save_geometry(window)

        window.events.closing += _on_closing
        webview.start()  # 阻塞到窗口关闭
    except Exception as e:  # noqa: BLE001
        print(f"[desktop] 窗口启动失败（{e}），降级浏览器。", flush=True)
        import webbrowser
        webbrowser.open(URL)
        server.run_server()


if __name__ == "__main__":
    main()
