"""DWG -> DXF：调用 AutoCAD 自带的命令行内核（accoreconsole）。

为什么不用 LibreDWG：accoreconsole 就是用户机器上 AutoCAD 自带的转换器，
保真度 100%（图层/线型/文字样式/动态块与手工另存一致），且不是"额外装一个软件"。
LibreDWG 只在机器上没有 AutoCAD 时才考虑，见计划文档 2.5。

另含插入：切到用户的 AutoCAD 桌面，把 (command "_.insert" ...) 直接打进命令行，
点一下位置即落块（与理正图库手感一致）。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import config

_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _candidates() -> list[Path]:
    out: list[Path] = []
    try:
        import winreg

        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for root in (
                r"SOFTWARE\Autodesk\AutoCAD",
                r"SOFTWARE\WOW6432Node\Autodesk\AutoCAD",
            ):
                try:
                    with winreg.OpenKey(hive, root) as k:
                        for i in range(winreg.QueryInfoKey(k)[0]):
                            ver = winreg.EnumKey(k, i)
                            try:
                                with winreg.OpenKey(k, ver) as kv:
                                    for j in range(winreg.QueryInfoKey(kv)[0]):
                                        prod = winreg.EnumKey(kv, j)
                                        with winreg.OpenKey(kv, prod) as kp:
                                            loc, _ = winreg.QueryValueEx(kp, "AcadLocation")
                                            p = Path(loc) / "accoreconsole.exe"
                                            if p.exists():
                                                out.append(p)
                            except OSError:
                                continue
                except OSError:
                    continue
    except Exception:
        pass

    for base in (r"C:\Program Files\Autodesk", r"D:\Program Files\Autodesk",
                 r"C:\Program Files (x86)\Autodesk"):
        d = Path(base)
        if d.is_dir():
            for sub in d.glob("AutoCAD *"):
                p = sub / "accoreconsole.exe"
                if p.exists():
                    out.append(p)
    return out


def _version_key(p: Path) -> int:
    """从路径里的年份判断版本高低，如 'AutoCAD 2026' -> 2026。"""
    for part in reversed(p.parts):
        digits = "".join(ch for ch in part if ch.isdigit())
        if len(digits) == 4:
            return int(digits)
    return 0


def find_accoreconsole(manual: str = "") -> Path | None:
    if manual and Path(manual).exists():
        return Path(manual)
    cands = _candidates()
    if not cands:
        return None
    cands.sort(key=_version_key, reverse=True)
    return cands[0]


def dwg_to_dxf(exe: Path, dwg: Path, out_dxf: Path, timeout: int = 180) -> tuple[bool, str]:
    """返回 (成功, 说明)。

    accoreconsole 对含中文的路径不稳（实测 C:\\temp 可用、含中文的工作区路径静默失败），
    所以统一在系统临时目录里转换，成功后再搬回目标位置。
    """
    tmpdir = Path(tempfile.gettempdir()) / "tuku_conv"
    tmpdir.mkdir(parents=True, exist_ok=True)
    stamp = f"{os.getpid()}_{int(time.time()*1000)}"
    tmp_dwg = tmpdir / f"in_{stamp}.dwg"
    tmp_dxf = tmpdir / f"out_{stamp}.dxf"
    scr = tmpdir / f"conv_{stamp}.scr"

    try:
        shutil.copy2(dwg, tmp_dwg)
        # 三行脚本：关掉文件对话框，DXFOUT 给路径，其余按默认值回车
        scr.write_text(
            "_.FILEDIA\n0\n_.DXFOUT\n" + str(tmp_dxf) + "\n\n",
            encoding="ascii", errors="ignore",
        )
        r = subprocess.run(
            [str(exe), "/i", str(tmp_dwg), "/s", str(scr)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, timeout=timeout,
            creationflags=_NO_WINDOW,
        )
        if not tmp_dxf.exists() or tmp_dxf.stat().st_size == 0:
            tail = r.stdout.decode("gbk", "ignore")[-300:] if r.stdout else ""
            return False, f"未生成 DXF（退出码 {r.returncode}）{tail}"
        out_dxf.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(tmp_dxf), str(out_dxf))
        return True, "ok"
    except subprocess.TimeoutExpired:
        return False, f"转换超时（>{timeout}s）"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"
    finally:
        for f in (tmp_dwg, scr, tmp_dxf):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass


# ---------------- 切到 CAD 窗口并发送命令 ----------------
#
# 背景：本机 AutoCAD 2026 不往 ROT 注册（GetActiveObject 全灭，Dispatch 会另起
# 空白实例），COM 走不通；用户期望的交互是「网页点插入 → CAD 弹到前台 →
# 图纸上点位置插入」。实现：队列文件 + 激活 CAD 窗口 + SendInput 往命令行打字。
# SendInput 是原始输入注入，绕过输入法，中文也能进命令行。

import ctypes
from ctypes import wintypes

_KEYEVENTF_UNICODE = 0x0004
_KEYEVENTF_KEYUP = 0x0002
_VK_RETURN = 0x0D
_VK_ESCAPE = 0x1B
_VK_MENU = 0x12


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT),
                ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


def _send(events: list) -> None:
    arr = (_INPUT * len(events))(*events)
    n = ctypes.windll.user32.SendInput(len(arr), arr, ctypes.sizeof(_INPUT))
    if n != len(arr):
        raise RuntimeError(f"SendInput 只发出 {n}/{len(arr)} 个事件（可能被权限策略拦截）")


def _press(vk: int) -> None:
    _send([
        _INPUT(1, _INPUT_UNION(ki=_KEYBDINPUT(vk, 0, 0, 0, 0))),
        _INPUT(1, _INPUT_UNION(ki=_KEYBDINPUT(vk, 0, _KEYEVENTF_KEYUP, 0, 0))),
    ])


def type_text(text: str, per_char: float = 0.002) -> None:
    """往当前前台窗口逐字输入（KEYEVENTF_UNICODE，支持中文，不受输入法影响）。"""
    for ch in text:
        code = ord(ch)
        _send([
            _INPUT(1, _INPUT_UNION(ki=_KEYBDINPUT(0, code, _KEYEVENTF_UNICODE, 0, 0))),
            _INPUT(1, _INPUT_UNION(ki=_KEYBDINPUT(0, code, _KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP, 0, 0))),
        ])
        time.sleep(per_char)


def _exe_of_window(hwnd: int) -> str:
    """窗口所属进程的可执行文件名（用于只认 acad.exe，排除标题里含 AutoCAD 的浏览器等）。"""
    try:
        import win32process
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(520)
            size = wintypes.DWORD(520)
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return buf.value.lower()
            return ""
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        return ""


# ---------------- 找到「用户真正在用的那个桌面」 ----------------
#
# 图库服务可能被别的账户/沙箱启动，那时默认桌面是独立的一个
# （沙箱桌面/后台会话桌面等），EnumWindows 只能看到自己启动的窗口，
# 你的 AutoCAD 窗口一个都看不见——表现就是「明明开着 CAD，却提示未找到」。
# 修复：先打开交互桌面 WinSta0\Default，把操作线程切过去，
# 之后枚举窗口、激活、发送按键都在你真实桌面上进行。

_WINSTA_ALL = 0x037F
_DESKTOP_ALL = 0x01FF
_UOI_NAME = 2


def _desk_name(handle: int) -> str:
    """桌面/窗口站的名字（WinAPI 要显式声明 argtypes，否则 64 位下拿不到）。"""
    need = wintypes.DWORD(0)
    u32 = ctypes.windll.user32
    fn = u32.GetUserObjectInformationW
    fn.restype = wintypes.BOOL
    fn.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                   wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    fn(wintypes.HANDLE(handle), _UOI_NAME, None, 0, ctypes.byref(need))
    if need.value <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(need.value // 2 + 2)
    if not fn(wintypes.HANDLE(handle), _UOI_NAME, ctypes.cast(buf, ctypes.c_void_p),
              need, ctypes.byref(need)):
        return ""
    return buf.value


def _current_desktop_name() -> str:
    u32 = ctypes.windll.user32
    return _desk_name(u32.GetThreadDesktop(ctypes.windll.kernel32.GetCurrentThreadId()))


def _open_interactive_desktop():
    """打开 WinSta0(交互窗口站) 的 Default 桌面。成功返回 (winsta, desk)，否则 (None, None)。"""
    u32 = ctypes.windll.user32
    u32.OpenWindowStationW.restype = wintypes.HANDLE
    u32.OpenDesktopW.restype = wintypes.HANDLE
    hws = u32.OpenWindowStationW("WinSta0", False, _WINSTA_ALL)
    if not hws:
        return None, None
    hdesk = u32.OpenDesktopW("Default", 0, False, _DESKTOP_ALL)
    if not hdesk:
        u32.CloseWindowStation(hws)
        return None, None
    return hws, hdesk


_DESK_LOCK = threading.Lock()


def _run_on_user_desktop(fn, *args, **kwargs):
    """在「你正在用的桌面」(WinSta0 Default) 上执行 fn。

    必须在独立线程里做：SetThreadDesktop 会永久改变该线程的桌面，
    Flask 的服务线程不能被这么改。调用方线程也碰不到你的 CAD——
    桌面/账户不同的时候，EnumWindows 看不到你的窗口，SendInput 会被静默丢弃。
    """
    box: dict = {}

    def _worker():
        u32 = ctypes.windll.user32
        hws, hdesk = _open_interactive_desktop()
        try:
            if hdesk:
                u32.SetThreadDesktop(hdesk)
            box["out"] = fn(*args, **kwargs)
        except Exception as e:  # noqa: BLE001
            box["out"] = {"_error": f"{type(e).__name__}: {e}"}
        finally:
            if hdesk:
                u32.CloseDesktop(hdesk)
            if hws:
                u32.CloseWindowStation(hws)

    with _DESK_LOCK:
        t = threading.Thread(target=_worker, name="tuku-cad-desk", daemon=True)
        t.start()
        t.join(40)
    if t.is_alive():
        return {"_error": "操作超时（40 秒），CAD 可能正忙或弹着对话框"}
    return box.get("out", {"_error": "未知错误"})


# 这些窗也是 acad.exe 的，但不是画图的主窗口，插命令打进去等于白打。
_NOT_MAIN_WINDOW = ("文本窗口", "Text Window", "命令行", "Command Line")


def find_cad_windows() -> list[tuple[int, str]]:
    """找 AutoCAD 主窗口（acad.exe、可见、非工具窗），按面积从大到小。

    不强制标题含 "AutoCAD"：探索者/天正等二次开发版的标题被改过，
    只认进程名 + 可见 + 非工具窗更宽松；再排除文本窗口/命令行这类附属窗。
    """
    try:
        import win32gui
    except ImportError:
        print("[cad] 缺少 pywin32（win32gui），无法查找 CAD 窗口", flush=True)
        return []
    out: list[tuple[int, str, int]] = []
    gwl_exstyle = -20          # GWL_EXSTYLE
    ws_ex_toolwindow = 0x00000080

    def cb(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return
            title = win32gui.GetWindowText(hwnd) or ""
            if not title:            # 阴影/辅助窗口没有标题，不是画图主窗口
                return
            if any(k in title for k in _NOT_MAIN_WINDOW):
                return
            if win32gui.GetWindowLong(hwnd, gwl_exstyle) & ws_ex_toolwindow:
                return
            if not _exe_of_window(hwnd).endswith("acad.exe"):
                return
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            area = max(0, r - l) * max(0, b - t)
            if area < 300 * 200:  # 太小的多半是浮动小窗，排除
                return
            out.append((hwnd, title, area))
        except Exception:
            return

    try:
        win32gui.EnumWindows(cb, None)
    except Exception as e:  # noqa: BLE001
        # 枚举本身出错（打包版 pywin32 异常等）时返回空，走「未检测到 CAD」兜底，
        # 而不是把异常抛给 Flask 导致连接被静默关闭
        print(f"[cad] EnumWindows 异常: {type(e).__name__}: {e}", flush=True)
        return []
    out.sort(key=lambda x: -x[2])
    return [(h, t) for h, t, _ in out]


def _click_titlebar(hwnd: int) -> bool:
    """在窗口标题栏上点一下把它激活（点完把鼠标放回原处）。

    最接近「用户亲手点一下」：系统拒绝程序发起的 SetForegroundWindow 时，
    一次真实点击仍能把窗口带到前台。

    安全红线：只点标题栏，绝不点绘图区。窗口最大化后标题栏可能只露出几像素
    甚至跑到屏幕外，这时宁可不点（返回 False，由调用方提示用户手动点），
    否则一下点到图面上会多出一个点、甚至选中/移动图元。
    """
    import win32gui

    u32 = ctypes.windll.user32
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    if r <= l or b <= t:
        return False

    try:
        client_top = win32gui.ClientToScreen(hwnd, (0, 0))[1]
    except Exception:
        return False
    title_h = client_top - t
    if title_h < 12:            # 标题栏没露出来（常见于最大化），不冒险
        return False

    x = (l + r) // 2
    y = t + max(4, title_h // 2)
    if y >= client_top:         # 再兜一次底：确保落在客户区之上
        return False

    sw, sh = u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)
    if sw <= 0 or sh <= 0:
        return False
    ax = int((x + 0.5) * 65535 / sw)
    ay = int((y + 0.5) * 65535 / sh)

    class _POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    prev = _POINT()
    u32.GetCursorPos(ctypes.byref(prev))
    u32.mouse_event(0x8001, ax, ay, 0, 0)   # MOVE | ABSOLUTE
    time.sleep(0.06)
    u32.mouse_event(0x0002, 0, 0, 0, 0)     # LEFTDOWN
    time.sleep(0.04)
    u32.mouse_event(0x0004, 0, 0, 0, 0)     # LEFTUP
    time.sleep(0.12)
    u32.SetCursorPos(prev.x, prev.y)        # 鼠标挪回原处，不干扰用户
    return True


def _is_maximized(hwnd: int) -> bool:
    """窗口是不是最大化（最大化后标题栏会被挤到屏幕外，点不到）。"""
    try:
        import win32gui

        wp = win32gui.GetWindowPlacement(hwnd)
        return wp[1] == 3      # SW_SHOWMAXIMIZED
    except Exception:
        return False


def _force_foreground(hwnd: int) -> bool:
    """把后台窗口提到前台，成功返回 True。

    手段按顺序试，全都不用「按 Alt 骗过限制」的老办法——
    Alt 会触发 AutoCAD Ribbon 的快捷键提示，视觉上就是界面闪一下。
    """
    import win32gui
    import win32process

    u32 = ctypes.windll.user32
    u32.SetForegroundWindow.restype = ctypes.c_int
    cur = ctypes.windll.kernel32.GetCurrentThreadId()

    def focused() -> bool:
        return win32gui.GetForegroundWindow() == hwnd

    # ① 附加到前台线程（和 CAD 线程）后 SetForegroundWindow —— 最正规的一条
    attached: list[int] = []
    for wnd in {win32gui.GetForegroundWindow(), hwnd} - {0, None}:
        try:
            tid = win32process.GetWindowThreadProcessId(wnd)[0]
            if tid and tid != cur and u32.AttachThreadInput(cur, tid, True):
                attached.append(tid)
        except Exception:
            continue
    try:
        try:
            win32gui.BringWindowToTop(hwnd)
        except Exception:
            pass
        try:
            u32.SetForegroundWindow(hwnd)
        except Exception:
            pass
    finally:
        for tid in attached:
            try:
                u32.AttachThreadInput(cur, tid, False)
            except Exception:
                pass
    for _ in range(4):
        if focused():
            return True
        time.sleep(0.12)

    # ② 点一下标题栏（等于用户亲手点窗口）。最大化时标题栏在屏幕外，
    #    先还原、点完再最大化回去，用户看到的只是窗口闪一下。
    was_max = _is_maximized(hwnd)
    if was_max:
        try:
            win32gui.ShowWindow(hwnd, 9)   # SW_RESTORE
            time.sleep(0.35)
        except Exception:
            was_max = False
    clicked = False
    try:
        clicked = _click_titlebar(hwnd)
    except Exception:
        clicked = False
    if clicked:
        for _ in range(6):
            if focused():
                break
            time.sleep(0.12)
    if was_max:
        try:
            win32gui.ShowWindow(hwnd, 3)   # SW_MAXIMIZE，恢复原样
            time.sleep(0.2)
        except Exception:
            pass
    if focused():
        return True

    # ③ 置顶一下再取消，把窗口带到最前
    try:
        win32gui.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002)
        time.sleep(0.1)
        win32gui.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0001 | 0x0002)
    except Exception:
        pass
    for _ in range(4):
        if focused():
            return True
        time.sleep(0.12)
    return False


def _activate_once(retries: int = 3) -> tuple[bool, int, str]:
    """在当前线程所在桌面上把 CAD 提到前台，并确认真的拿到了焦点。

    返回 (成功, hwnd, 标题)。找不到窗口时 hwnd 为 0；
    找到窗口但抢不到焦点时，hwnd 非 0、成功为 False —— 调用方据此提示用户，
    绝不能「以为激活成功就打字」：焦点在别的窗口上时，命令会打错地方。

    刚切到用户桌面时 EnumWindows 偶尔会短暂返回空（窗口正在刷新），
    所以找不到就重试几次，避免误报「未检测到 CAD」。
    """
    wins: list[tuple[int, str]] = []
    for attempt in range(max(1, retries)):
        wins = find_cad_windows()
        if wins:
            break
        if attempt + 1 < retries:
            time.sleep(0.35)
    if not wins:
        return False, 0, ""
    import win32gui

    sw_restore = 9
    hwnd, title = wins[0]
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, sw_restore)
            time.sleep(0.25)
        if win32gui.GetForegroundWindow() == hwnd:
            return True, hwnd, title
        if _force_foreground(hwnd):
            time.sleep(0.2)  # 等窗口真正拿到焦点
            return True, hwnd, title
    except Exception as e:  # noqa: BLE001
        print(f"[cad] 激活 CAD 窗口失败: {type(e).__name__}: {e}", flush=True)
    return False, hwnd, title


def _focused_on(hwnd: int) -> bool:
    """前台窗口是不是 CAD（或它的子窗口）。"""
    try:
        import win32gui

        fg = win32gui.GetForegroundWindow()
        if fg == hwnd:
            return True
        return win32gui.GetAncestor(fg, 2) == hwnd  # GA_ROOT
    except Exception:
        return False


def activate_cad() -> tuple[bool, str]:
    """把 AutoCAD 主窗口提到前台（已经在前台就什么都不做）。返回 (成功, 窗口标题)。"""
    ok, _hwnd, title = _run_on_user_desktop(_activate_once)
    if not isinstance(ok, bool):
        return False, ""
    return ok, title


# "块名=路径" 语法让插入的块用显示名；'=' 不能出现在块名里。
_BLOCK_ILLEGAL = '\\/:*?"<>|='


def _stage_short(src: Path) -> Path:
    """把块文件复制到短的 ASCII 暂存路径，返回副本路径。

    名字由内容指纹决定（`tuku/TK_a1b2c3d4.dwg`），三个好处：
    - 全 ASCII、短：命令行逐字输入不会踩中文/转义、也不怕路径太长；
    - 同一块反复插入落到同一个文件 → AutoCAD 复用同一个块定义，
      不会在图纸里堆一堆「块1、块2」；
    - 块名稳定可读（TK_xxxxxxxx），不是随机的 s123456。

    扩展名必须保留：库里有 .dxf 和 .dwg 两种，统一改 .dwg 会让 DXF 插不进去。
    """
    import hashlib

    suffix = src.suffix.lower() or ".dwg"
    digest = hashlib.sha256()
    with open(src, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    name = f"TK_{digest.hexdigest()[:8]}"

    pub = Path(tempfile.gettempdir()) / "tuku"
    try:
        pub.mkdir(parents=True, exist_ok=True)
        probe = pub / ".w"
        probe.write_bytes(b"1")
        probe.unlink(missing_ok=True)
        dst = pub / f"{name}{suffix}"
        if not dst.exists() or dst.stat().st_size != src.stat().st_size:
            shutil.copy2(src, dst)
    except OSError:
        d = config.TMP / "stage"
        d.mkdir(parents=True, exist_ok=True)
        dst = d / f"{name}{suffix}"
        if not dst.exists() or dst.stat().st_size != src.stat().st_size:
            shutil.copy2(src, dst)

    try:
        cutoff = time.time() - 24 * 3600
        for f in dst.parent.glob("TK_*"):
            if f != dst and f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
    except Exception:
        pass
    return dst


def _no_cad_hint() -> str:
    """找不到 CAD 时说清楚下一步该做什么，而不是干巴巴一句「未检测到」。"""
    try:
        import subprocess

        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq acad.exe", "/NH"],
            capture_output=True, text=True, timeout=6,
            creationflags=_NO_WINDOW,
        ).stdout or ""
    except Exception:  # noqa: BLE001
        out = ""
    if "acad.exe" in out.lower():
        return ("检测到 AutoCAD 进程，但没有可插入的图纸窗口。"
                "请在 CAD 里打开或新建一张图纸（不要在启动画面/欢迎页），再点一次插入。")
    return ("没有检测到正在运行的 AutoCAD。请先打开 AutoCAD 并载入一张图纸，再点一次插入。")


def _send_expr(expr: str) -> dict:
    """把一段 AutoLISP 表达式直接打到 CAD 命令行（不走 .scr）。

    为什么不用脚本：AutoCAD 2026 在 .scr 里执行 (command "_.insert" ...)
    会报「调用(*push-error-using-command*)前无法从 *error* 调用(command)」，
    命令根本不会执行；而同样的表达式直接在命令行里跑完全正常。
    所以这里跟理正一样，只发一段表达式，其余交互交给 CAD。
    """
    def _once() -> dict:
        ok, hwnd, title = _activate_once()
        if not ok:
            if hwnd:
                return {"ok": False,
                        "error": "CAD 窗口找到了，但没法把它切到最前。"
                                 "请手动点一下 AutoCAD 窗口，再点一次插入。"}
            return {"ok": False, "error": _no_cad_hint()}
        _press(_VK_ESCAPE)
        time.sleep(0.3)
        _press(_VK_ESCAPE)
        time.sleep(0.3)
        if not _focused_on(hwnd):
            # 焦点被抢走了：这时候打字会打到别处，宁可不发
            return {"ok": False,
                    "error": "CAD 没拿到输入焦点，为避免把命令打到别处，这次没发。请手动点一下 AutoCAD 窗口，再点一次插入。"}
        type_text(expr, 0.004)
        time.sleep(0.2)
        _press(_VK_RETURN)
        return {"ok": True, "doc": title, "mode": "type"}

    out = _run_on_user_desktop(_once)
    if not isinstance(out, dict):
        return {"ok": False, "error": "CAD 操作没有返回结果"}
    if out.get("_error"):
        return {"ok": False, "error": f"无法操作 CAD：{out['_error']}"}
    return out


def insert_via_command(item: dict, scale: float = 1.0, rotation: float = 0.0) -> dict:
    """插入单个块：点一下位置就落块，比例/旋转用面板里的值。

    表达式结构（实测可用）：
        (command "_.insert" "路径" pause 比例 比例 旋转)
    pause 让 CAD 等你点插入点；之后比例和旋转直接取给好的值，
    不再追问，所以点完就落块 —— 和理正图库的手感一致。

    两个坑，都踩过：
    - 不能写成 "块名=路径"：库里多数图块的内部块名与文件名相同，
      AutoCAD 会判定「XXX 参照本身」，命令直接失败。
    - 不能把这段放进 .scr 脚本：AutoCAD 2026 在脚本里执行 (command ...)
      会报「调用(*push-error-using-command*)前无法从 *error* 调用(command)」，
      命令根本不会执行。直接打进命令行才正常，理正也是这么做。
    """
    src = Path(item["path"])
    name = ("".join(ch for ch in (item.get("name") or "") if ch not in _BLOCK_ILLEGAL)
            .strip() or src.stem)
    try:
        path = str(_stage_short(src)).replace(chr(92), "/")
    except OSError:
        path = str(src).replace(chr(92), "/")
    scale, rotation = _num(scale, rotation)

    expr = (f'(command "_.insert" "{path}" pause '
            f'{scale:.6g} {scale:.6g} {rotation:.6g})')
    r = _send_expr(expr)
    if not r.get("ok"):
        return r
    print(f"[cad] 已切到 CAD，点一下位置插 {name} -> {r.get('doc', '')}", flush=True)
    return {"ok": True, "doc": r.get("doc", ""), "name": name, "mode": r.get("mode"),
            "scale": scale, "rotation": rotation}


def insert_at(item: dict, point: tuple[float, float] = (0.0, 0.0),
              scale: float = 1.0, rotation: float = 0.0) -> dict:
    """不点、直接插到指定坐标（测试或脚本用）：一次给全路径/点/比例/旋转。"""
    src = Path(item["path"])
    name = ("".join(ch for ch in (item.get("name") or "") if ch not in _BLOCK_ILLEGAL)
            .strip() or src.stem)
    try:
        path = str(_stage_short(src)).replace(chr(92), "/")
    except OSError:
        path = str(src).replace(chr(92), "/")
    scale, rotation = _num(scale, rotation)
    pt = f"{point[0]:.6g},{point[1]:.6g}"
    r = _send_expr(f'(command "_.insert" "{path}" "{pt}" '
                   f'{scale:.6g} {scale:.6g} {rotation:.6g})')
    if not r.get("ok"):
        return r
    return {"ok": True, "doc": r.get("doc", ""), "name": name, "scale": scale,
            "rotation": rotation, "point": list(point)}


def _num(scale, rotation) -> tuple[float, float]:
    """比例/旋转的容错解析，非法值回落到 1:1、0°。"""
    try:
        scale = float(scale)
    except (TypeError, ValueError):
        scale = 1.0
    try:
        rotation = float(rotation)
    except (TypeError, ValueError):
        rotation = 0.0
    if scale <= 0 or scale != scale:
        scale = 1.0
    if rotation != rotation:
        rotation = 0.0
    return scale, rotation


def insert_many_via_command(items: list[dict], scale: float = 1.0,
                            rotation: float = 0.0) -> dict:
    """多块插入：每块一条独立 (command ...)，一块接一块等你点位置。

    不用 (progn ...) 包起来：只要有一个图块坏掉，progn 会让整串命令都停下，
    后面的块一个都插不进去；分开写则坏一块、跳过一块，其余照常。
    每条命令末尾的 (princ) 把返回值吞掉，命令行上不会刷一堆 nil。
    """
    scale, rotation = _num(scale, rotation)
    names: list[str] = []
    parts: list[str] = []
    for item in items:
        src = Path(item["path"])
        name = ("".join(ch for ch in (item.get("name") or "") if ch not in _BLOCK_ILLEGAL)
                .strip() or src.stem)
        try:
            path = str(_stage_short(src)).replace(chr(92), "/")
        except OSError:
            path = str(src).replace(chr(92), "/")
        parts.append(f'(command "_.insert" "{path}" pause {scale:.6g} {scale:.6g} '
                     f'{rotation:.6g}) (princ)')
        names.append(name)

    expr = " ".join(parts)
    r = _send_expr(expr)
    if not r.get("ok"):
        return r
    print(f"[cad] 已切到 CAD，连续插入 {len(names)} 块", flush=True)
    return {"ok": True, "doc": r.get("doc", ""), "names": names, "mode": r.get("mode"),
            "scale": scale, "rotation": rotation}


def _has_zone_identifier(path: Path) -> bool:
    """检查文件是否带有 Windows 下载标记（Zone.Identifier / Mark-of-the-Web）。"""
    if os.name != "nt":
        return False
    try:
        fn = ctypes.windll.kernel32.GetFileAttributesW
        fn.argtypes = [wintypes.LPCWSTR]
        fn.restype = wintypes.DWORD
        attrs = fn(f"{path}:Zone.Identifier")
        return attrs != 0xFFFFFFFF
    except Exception:  # noqa: BLE001
        return False


def _unblock_file(path: Path) -> bool:
    """移除文件的 Zone.Identifier 备用数据流，避免 AutoCAD NETLOAD 报 0x80131515。"""
    if os.name != "nt":
        return True
    if not _has_zone_identifier(path):
        return True
    try:
        fn = ctypes.windll.kernel32.DeleteFileW
        fn.argtypes = [wintypes.LPCWSTR]
        fn.restype = wintypes.BOOL
        fn(f"{path}:Zone.Identifier")
    except Exception:  # noqa: BLE001
        return False
    return not _has_zone_identifier(path)


def unblock_plugins() -> None:
    """启动时尝试解除插件目录下所有 DLL 的下载锁定标记。"""
    plugin_dir = config.BASE / "插件"
    if not plugin_dir.is_dir():
        return
    for dll in plugin_dir.rglob("*.dll"):
        _unblock_file(dll)


def _prepare_loadable_dll(dll: Path) -> Path:
    """解除原文件下载标记，并始终在 %TEMP%\\tuku 写出干净的纯 ASCII 副本供 NETLOAD 加载。

    这样即便程序解压在 Downloads、带空格/括号/中文路径、OneDrive 或只读目录，
    都不会触发 AutoCAD .NET Framework 的 0x80131515（loadFromRemoteSources）错误。
    """
    dll = dll.resolve()
    _unblock_file(dll)
    import hashlib

    try:
        raw = dll.read_bytes()
        tag = hashlib.sha256(raw).hexdigest()[:8]
        dst_dir = Path(tempfile.gettempdir()) / "tuku"
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / f"{dll.stem}_{dll.parent.name}_{tag}{dll.suffix}"
        if not dst.exists() or dst.stat().st_size != len(raw):
            dst.write_bytes(raw)
        _unblock_file(dst)
        return dst
    except OSError:
        return dll


def _xzrk_dll_for_hwnd(hwnd: int) -> Path | None:
    """根据当前 AutoCAD 进程路径选择合适的 Xzrk.dll（net8 / net48）。"""
    exe = _exe_of_window(hwnd)
    m = re.search(r"autocad\s+(\d{4})", exe, re.IGNORECASE)
    version = int(m.group(1)) if m else 0
    flavors = ("net48", "net8") if 2020 <= version < 2025 else ("net8", "net48")
    for flavor in flavors:
        p = config.BASE / "插件" / flavor / "Xzrk.dll"
        if p.exists():
            return p
    return None


def start_xzrk_in_cad() -> dict:
    """切到 AutoCAD 前台，必要时自动加载 Xzrk.dll，然后启动 XZRK 框选入库命令。"""
    def _once() -> dict:
        ok, hwnd, title = _activate_once()
        if not ok:
            if hwnd:
                return {
                    "ok": False,
                    "error": "CAD 窗口找到了，但没法把它切到最前。请手动点一下 AutoCAD 窗口，再点一次新增入库。",
                }
            return {"ok": False, "error": _no_cad_hint()}
        _press(_VK_ESCAPE)
        time.sleep(0.25)
        _press(_VK_ESCAPE)
        time.sleep(0.25)
        if not _focused_on(hwnd):
            return {
                "ok": False,
                "error": "CAD 没拿到输入焦点，为避免把命令打到别处，这次没发。请手动点一下 AutoCAD 窗口，再点一次新增入库。",
            }
        dll = _xzrk_dll_for_hwnd(hwnd)
        if dll is not None:
            load_dll = _prepare_loadable_dll(dll)
            dll_str = str(load_dll).replace("\\", "/")
            type_text(f'(if (not (getcname "XZRK")) (command "_.NETLOAD" "{dll_str}")) (princ)', 0.003)
            time.sleep(0.15)
            _press(_VK_RETURN)
            time.sleep(0.4)
        if not _focused_on(hwnd):
            return {
                "ok": False,
                "error": "AutoCAD 可能弹出了插件加载安全提示，请在 CAD 窗口确认加载后再试。",
            }
        type_text("XZRK", 0.006)
        time.sleep(0.12)
        _press(_VK_RETURN)
        return {"ok": True, "doc": title, "dll": str(dll) if dll else ""}

    out = _run_on_user_desktop(_once)
    if not isinstance(out, dict):
        return {"ok": False, "error": "CAD 操作没有返回结果"}
    if out.get("_error"):
        return {"ok": False, "error": f"无法操作 CAD：{out['_error']}"}
    return out
