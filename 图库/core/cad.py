"""DWG -> DXF：调用 AutoCAD 自带的命令行内核（accoreconsole）。

为什么不用 LibreDWG：accoreconsole 就是用户机器上 AutoCAD 自带的转换器，
保真度 100%（图层/线型/文字样式/动态块与手工另存一致），且不是"额外装一个软件"。
LibreDWG 只在机器上没有 AutoCAD 时才考虑，见计划文档 2.5。

另含 COM 插入：把库里的块一键插入正在运行的 AutoCAD 当前图纸。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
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


# ---------------- 插入到 AutoCAD（COM / ActiveX） ----------------

_ILLEGAL = '\\/:*?"<>|'


def _safe_name(name: str) -> str:
    """显示名转合法文件名：去掉路径非法字符，截断到 60 字。"""
    s = "".join(ch for ch in (name or "").strip() if ch not in _ILLEGAL)
    return s.strip(" .")[:60]


def _stage(ins_dir: Path, src: Path, name: str) -> Path:
    """复制到 data/tmp/insert/<显示名>.<ext>。

    为什么复制再插入：INSERT 一个图形文件时，块名取的是文件名。
    库里文件是哈希命名，直接插会让用户图纸里全是哈希块名；
    用显示名命名副本，插进去的块名就是「框架梁-001」这种可读名字。
    """
    dst = ins_dir / f"{name}{src.suffix.lower()}"
    shutil.copy2(src, dst)
    return dst


def _dxf_2007(dxf: Path, out: Path) -> Path | None:
    """ezdxf 降版到 DXF 2007（AC1021），给 2014~2017 用。"""
    try:
        import ezdxf
        doc = ezdxf.readfile(str(dxf))
        doc.saveas(str(out), dxfversion="AC1021")
        return out
    except Exception:
        return None


def _make_compat(src: Path, exe: Path | None, ins_dir: Path, name: str) -> Path | None:
    """生成一份 DXF 2007 副本：DWG 先经 accoreconsole 转 DXF 再降版。"""
    dxf = src
    if src.suffix.lower() == ".dwg":
        if exe is None:
            return None
        out = ins_dir / f"{name}_conv.dxf"
        ok, _ = dwg_to_dxf(exe, src, out)
        if not ok:
            return None
        dxf = out
    return _dxf_2007(dxf, ins_dir / f"{name}_2007.dxf")


def _acad_progid_candidates() -> list[str]:
    """注册表里发现 AutoCAD.Application* ProgID，版本高的在前。

    多版本共存时通用 ProgID 不一定指向正在运行的那个版本，逐个试。
    """
    cands = ["AutoCAD.Application"]
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "") as k:
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(k, i)
                except OSError:
                    break
                i += 1
                if name.startswith("AutoCAD.Application."):
                    try:
                        winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, name + r"\CLSID")
                    except OSError:
                        continue  # 没有 CLSID 的 ProgID 连不上，直接跳过
                    cands.append(name)
    except Exception:
        pass
    def ver(p: str):
        try:
            return tuple(int(x) for x in p.rsplit(".", 2)[-2:])
        except Exception:
            return (0, 0)
    return sorted(set(cands), key=ver, reverse=True)


def _attach_acad():
    """连上正在运行的 AutoCAD，失败返回 None。

    走 GetActiveObject（ROT）。个别机器上 AutoCAD 不往 ROT 注册自己
    （本机 2026 实测：所有 ProgID 都 MK_E_UNAVAILABLE），此时靠
    queue_for_insert + CAD 端 xzdc 命令兜底，见 insert 流程。
    """
    import win32com.client

    for progid in _acad_progid_candidates():
        try:
            return win32com.client.GetActiveObject(progid)
        except Exception:
            continue
    return None


def queue_for_insert(items: list[dict]) -> dict:
    """COM 连不上时的兜底：把块放进 <入库目录>\\待插入\\，CAD 端输 xzdc 拉取。

    items: [{path, name}]，同显示名直接覆盖（内容不会变，文件不可变是契约）。
    """
    inbox = config.inbox_path()
    qdir = inbox / "待插入"
    qdir.mkdir(parents=True, exist_ok=True)
    names: list[str] = []
    for it in items:
        src = Path(it["path"])
        name = _safe_name(it.get("name")) or src.stem
        dst = qdir / f"{name}{src.suffix.lower()}"
        shutil.copy2(src, dst)
        names.append(name)
    return {"ok": True, "queued": len(names), "names": names,
            "queue_dir": str(qdir)}


def insert_to_cad(items: list[dict], accoreconsole_exe: Path | None = None) -> dict:
    """把图块插入到正在运行的 AutoCAD 当前图纸。

    items: [{path: 库内文件绝对路径, name: 显示名, w: bbox宽}]
    插入位置：当前视图中心（UCS→WCS 换算）；多个沿 UCS +X 依次排开。
    返回 {ok, n, names, fails, doc} 或 {ok: False, error}。
    """
    try:
        import pythoncom
        import win32com.client
    except ImportError:
        return {"ok": False, "error": "缺少 pywin32 组件"}

    try:
        pythoncom.CoInitialize()  # Flask 是 threaded 的，每个线程都要初始化 COM
    except Exception:
        pass
    try:
        acad = _attach_acad()
        if acad is None:
            return {"ok": False, "error": "未连上正在运行的 AutoCAD",
                    "com_failed": True}
        doc = getattr(acad, "ActiveDocument", None)
        if doc is None:
            return {"ok": False, "error": "AutoCAD 里没有打开的图纸，请先新建或打开一张。"}

        # 当前视图中心（UCS 坐标）换算成 WCS，作为插入基准点
        xd = (1.0, 0.0, 0.0)
        base = (0.0, 0.0, 0.0)
        try:
            ctr = doc.GetVariable("VIEWCTR")
            org = doc.GetVariable("UCSORG")
            xd = tuple(float(v) for v in doc.GetVariable("UCSXDIR"))
            yd = tuple(float(v) for v in doc.GetVariable("UCSYDIR"))
            cx, cy = float(ctr[0]), float(ctr[1])
            base = (float(org[0]) + cx * xd[0] + cy * yd[0],
                    float(org[1]) + cx * xd[1] + cy * yd[1],
                    float(org[2]) + cx * xd[2] + cy * yd[2])
        except Exception:
            pass

        # 插到当前空间：模型空间还是图纸空间
        try:
            sp = doc.ModelSpace if doc.ActiveLayout.ModelType else doc.PaperSpace
        except Exception:
            sp = doc.ModelSpace

        ins_dir = config.TMP / "insert"
        ins_dir.mkdir(parents=True, exist_ok=True)

        names: list[str] = []
        fails: list[str] = []
        x_off = 0.0
        for it in items:
            src = Path(it["path"])
            name = _safe_name(it.get("name")) or src.stem
            w = float(it.get("w") or 0)
            pt = (base[0] + x_off * xd[0], base[1] + x_off * xd[1],
                  base[2] + x_off * xd[2])
            x_off += w * 1.2 if w > 0 else 0.0
            try:
                dst = _stage(ins_dir, src, name)
            except OSError as e:
                fails.append(f"{name}：复制失败 {e}")
                continue
            err: Exception | None = None
            for attempt_path in (dst, _make_compat(dst, accoreconsole_exe, ins_dir, name)):
                if attempt_path is None:
                    continue
                try:
                    sp.InsertBlock(pt, str(attempt_path), 1.0, 1.0, 1.0, 0.0)
                    err = None
                    break
                except Exception as e:  # noqa: BLE001
                    err = e
            if err is None:
                names.append(name)
            else:
                fails.append(f"{name}：{_friendly_com_error(err)}")

        # 把 CAD 窗口提到最前，用户立刻看到插入结果
        try:
            acad.Visible = True
            import win32gui
            win32gui.SetForegroundWindow(int(acad.HWND))
        except Exception:
            pass

        return {"ok": True, "n": len(names), "names": names, "fails": fails,
                "doc": getattr(doc, "Name", "")}
    finally:
        try:
            pythoncom.CoUninitialize()
        except Exception:
            pass


def _friendly_com_error(err: Exception) -> str:
    s = str(err)
    if "0x8004" in s or "eFileAccessErr" in s or "open" in s.lower():
        return "图纸当前被占用（正在执行别的命令？请回车或 Esc 后重试）"
    if "version" in s.lower() or "cannot" in s.lower():
        return "文件版本不被当前 CAD 支持"
    return s[:120]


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


def find_cad_windows() -> list[tuple[int, str]]:
    """找 AutoCAD 主窗口（acad.exe、可见、标题含 AutoCAD），按面积从大到小。"""
    try:
        import win32con
        import win32gui
    except ImportError:
        return []
    out: list[tuple[int, str, int]] = []

    def cb(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return
            title = win32gui.GetWindowText(hwnd) or ""
            if "AutoCAD" not in title:
                return
            if win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOOLWINDOW:
                return
            if not _exe_of_window(hwnd).endswith("acad.exe"):
                return
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            out.append((hwnd, title, max(0, r - l) * max(0, b - t)))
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


def _force_foreground(hwnd: int) -> None:
    """把后台窗口提到前台：AttachThreadInput 方案。

    不用「按 Alt 骗过限制」的老办法——Alt 会触发 AutoCAD Ribbon 的
    快捷键提示，视觉上就是界面闪一下。
    """
    import win32gui
    import win32process

    cur = ctypes.windll.kernel32.GetCurrentThreadId()
    fg = win32gui.GetForegroundWindow()
    u32 = ctypes.windll.user32
    attached: list[int] = []
    for wnd in {fg, hwnd} - {0, None}:
        tid = win32process.GetWindowThreadProcessId(wnd)[0]
        if tid and tid != cur and u32.AttachThreadInput(cur, tid, True):
            attached.append(tid)
    try:
        try:
            win32gui.BringWindowToTop(hwnd)
        except Exception:
            pass
        try:
            win32gui.SetActiveWindow(hwnd)
        except Exception:
            pass
        win32gui.SetForegroundWindow(hwnd)
    finally:
        for tid in attached:
            u32.AttachThreadInput(cur, tid, False)


def activate_cad() -> tuple[bool, str]:
    """把 AutoCAD 主窗口提到前台（已经在前台就什么都不做）。返回 (成功, 窗口标题)。"""
    wins = find_cad_windows()
    if not wins:
        return False, ""
    import win32con
    import win32gui

    hwnd, title = wins[0]
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        if win32gui.GetForegroundWindow() != hwnd:
            _force_foreground(hwnd)
    except Exception:
        return False, title
    time.sleep(0.35)  # 等窗口真正拿到焦点
    return True, title


def xzdc_load_expr() -> str:
    """(load "...xzrk.lsp") 表达式：先重载脚本，保证 CAD 里一定有 XZDC 命令。

    路径要同时兼容两种布局：开发版在 <项目根>/原型（BASE=图库），
    打包版在 <exe目录>/原型（BASE=exe目录）。两个候选都试，找到就用。
    """
    for base in (config.BASE / "原型", config.BASE.parent / "原型"):
        lsp = base / "xzrk.lsp"
        if lsp.exists():
            return f'(load "{str(lsp).replace(chr(92), "/")}")'
    return ""


def send_insert_command() -> dict:
    """切到 CAD，先 Esc 清空命令行，再发送「加载脚本 + 执行 XZDC」。

    用一行 (progn (load ...) (c:XZDC)) 而不是分两条命令：
    如果 CAD 弹出安全确认框（SECURELOAD），它只会拦住这一次回车，
    用户点掉对话框后表达式继续执行，不会有后续按键被对话框吃掉。

    现在仅作为批量插入的备用通道；单个插入走 paste_to_cad（剪贴板+Ctrl+V，
    不依赖 lsp），见下。
    """
    ok, title = activate_cad()
    if not ok:
        return {"ok": False, "error": "未检测到正在运行的 AutoCAD 窗口"}
    _press(_VK_ESCAPE)
    time.sleep(0.12)
    _press(_VK_ESCAPE)
    time.sleep(0.2)
    expr = xzdc_load_expr()
    line = f"(progn {expr} (c:XZDC))" if expr else "XZDC"
    type_text(line)
    _press(_VK_RETURN)
    return {"ok": True, "doc": title}


# ---------------- 插入主方案：命令行发 INSERT（理正模式，不需要 lsp） ----------------
#
# 参照理正图库的做法：向命令行发送 (command "_.insert" "块名=路径")，
# 之后是 CAD 原生交互——点取插入点 → X 比例 → Y 比例（回车=默认 1）。
# "块名=路径" 语法让插入的块用显示名，不需要哈希名副本文件。
# 多选批量时多条命令不能连发（插入点提示会把后续字符当坐标吃掉），
# 走 XZDC 队列循环（send_insert_command）。

_BLOCK_ILLEGAL = '\\/:*?"<>|='


def _stage_short(src: Path) -> Path:
    """复制到短 ASCII 暂存路径（%TEMP%/tuku_insert/t<毫秒>.dwg）。

    用短暂存把 -INSERT 命令长度从 130+ 压到 ~60，减少逐字输入时的命令行闪动；
    顺手清掉 2 小时前的旧暂存，避免堆积。
    """
    d = Path(tempfile.gettempdir()) / "tuku_insert"
    d.mkdir(parents=True, exist_ok=True)
    dst = d / f"t{int(time.time() * 1000)}.dwg"
    shutil.copy2(src, dst)
    try:
        cutoff = time.time() - 7200
        for f in d.glob("t*.dwg"):
            if f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
    except Exception:
        pass
    return dst


def insert_via_command(item: dict, scale: float = 1.0, rotation: float = 0.0) -> dict:
    """理正式插入单个块：激活 CAD → 发 -INSERT，点基点后按 scale/rotation 直接完成。

    用 -INSERT（不是 INSERT）+ pause + 预设参数：点完插入点不再提示 X/Y 比例
    和旋转，直接按给定值落块（默认 1:1、0°）。改比例/旋转在网页输入框里做，
    不引入 lsp，也不打断「点基点即完成」的高效流程。
    """
    ok, title = activate_cad()
    if not ok:
        return {"ok": False, "error": "未检测到正在运行的 AutoCAD 窗口"}
    src = Path(item["path"])
    name = ("".join(ch for ch in (item.get("name") or "") if ch not in _BLOCK_ILLEGAL)
            .strip() or src.stem)
    try:
        staged = _stage_short(src)
        path = str(staged).replace("\\", "/")
    except OSError:
        path = str(src).replace("\\", "/")
    try:
        scale = float(scale)
    except (TypeError, ValueError):
        scale = 1.0
    try:
        rotation = float(rotation)
    except (TypeError, ValueError):
        rotation = 0.0
    if scale <= 0:
        scale = 1.0
    print(f"[cad] 激活窗口 OK: {title}", flush=True)
    # 两次 Esc：可靠取消任何待执行的命令（如残留的 ERASE），再开始输入
    _press(_VK_ESCAPE)
    time.sleep(0.1)
    _press(_VK_ESCAPE)
    time.sleep(0.15)
    # -INSERT：块名=路径 → pause 点基点 → X比例 Y比例 旋转 用预设值，点完即完成。
    # 命令用短暂存路径压缩到 ~60 字符，逐字输入也在命令行快速过一遍，闪动可接受。
    line = (f'(command "_.-insert" "{name}={path}" pause '
            f'{scale:.6g} {scale:.6g} {rotation:.6g})')
    print(f"[cad] 发送命令 ({len(line)} 字符)", flush=True)
    type_text(line)
    _press(_VK_RETURN)
    print("[cad] 命令已发送", flush=True)
    return {"ok": True, "doc": title, "name": name,
            "scale": scale, "rotation": rotation}


# ---------------- 备选：剪贴板文件 + Ctrl+V ----------------
#
# 等价于用户在资源管理器里 Ctrl+C 一个 DWG、回到 CAD 里 Ctrl+V：
# 块附着到光标，单击图面放置（1:1、0°、用 INSBASE 基点）。
# 不需要任何 CAD 端代码，剪贴板 CF_HDROP 是 Windows 标准格式。

_VK_CONTROL = 0x11
_VK_V = 0x56
_VK_SHIFT = 0x10
_VK_INSERT = 0x2D


def set_clipboard_files(paths: list) -> bool:
    """把文件放进剪贴板（CF_HDROP），等价于在资源管理器里复制文件。"""
    try:
        import struct

        import win32clipboard
        import win32con
    except ImportError:
        return False
    files = "\0".join(str(p) for p in paths) + "\0"
    # DROPFILES 头：列表偏移 20、pt(0,0)、fNC=0、fWide=1(Unicode)
    blob = struct.pack("<IiiII", 20, 0, 0, 0, 1) + files.encode("utf-16-le")
    try:
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_HDROP, blob)
        finally:
            win32clipboard.CloseClipboard()
        return True
    except Exception:
        return False


def send_ctrl_v() -> None:
    _send([
        _INPUT(1, _INPUT_UNION(ki=_KEYBDINPUT(_VK_CONTROL, 0, 0, 0, 0))),
        _INPUT(1, _INPUT_UNION(ki=_KEYBDINPUT(_VK_V, 0, 0, 0, 0))),
        _INPUT(1, _INPUT_UNION(ki=_KEYBDINPUT(_VK_V, 0, _KEYEVENTF_KEYUP, 0, 0))),
        _INPUT(1, _INPUT_UNION(ki=_KEYBDINPUT(_VK_CONTROL, 0, _KEYEVENTF_KEYUP, 0, 0))),
    ])


def send_shift_insert() -> None:
    """Shift+Insert：AutoCAD 把剪贴板文本粘进命令行（Ctrl+V 是 PASTECLIP，会粘成文字对象）。"""
    _send([
        _INPUT(1, _INPUT_UNION(ki=_KEYBDINPUT(_VK_SHIFT, 0, 0, 0, 0))),
        _INPUT(1, _INPUT_UNION(ki=_KEYBDINPUT(_VK_INSERT, 0, 0, 0, 0))),
        _INPUT(1, _INPUT_UNION(ki=_KEYBDINPUT(_VK_INSERT, 0, _KEYEVENTF_KEYUP, 0, 0))),
        _INPUT(1, _INPUT_UNION(ki=_KEYBDINPUT(_VK_SHIFT, 0, _KEYEVENTF_KEYUP, 0, 0))),
    ])


def paste_text_to_command(text: str) -> bool:
    """把整段命令放进剪贴板（纯文本），Shift+Insert 一次粘进命令行。

    AutoCAD 的命令行粘贴是 Shift+Insert；Ctrl+V 是 PASTECLIP，
    空闲时会把文字粘成图上的 MText 对象（用户看到的「粘的是路径不是图形」）。
    Shift+Insert 则把文本送进命令行，回车即执行 -INSERT。
    """
    try:
        import win32clipboard
        import win32con

        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
        finally:
            win32clipboard.CloseClipboard()
        send_shift_insert()
        return True
    except Exception:
        return False


def paste_to_cad(paths: list) -> dict:
    """把文件粘进 CAD：剪贴板 → 激活窗口 → Esc 清命令行 → Ctrl+V。

    块会附着到光标上，用户在图面单击放置；再按 Ctrl+V 还能再插一份。
    """
    if not set_clipboard_files(paths):
        return {"ok": False, "error": "写剪贴板失败"}
    ok, title = activate_cad()
    if not ok:
        return {"ok": False, "error": "未检测到正在运行的 AutoCAD 窗口"}
    _press(_VK_ESCAPE)
    time.sleep(0.12)
    _press(_VK_ESCAPE)
    time.sleep(0.3)  # 等窗口焦点和剪贴板都稳定
    send_ctrl_v()
    return {"ok": True, "doc": title}


def paste_one_to_cad(item: dict) -> dict:
    """单个插入的默认路径：把「显示名副本」放进剪贴板 → 切到 CAD → Ctrl+V。

    块以显示名插入（1:1、0°、INSBASE 基点），附着到光标上，单击放置。
    相比命令行逐字发 -INSERT，没有命令行闪动，切窗更稳。
    """
    src = Path(item["path"])
    name = ("".join(ch for ch in (item.get("name") or "") if ch not in _BLOCK_ILLEGAL)
            .strip() or src.stem)
    ins_dir = config.TMP / "insert"
    ins_dir.mkdir(parents=True, exist_ok=True)
    try:
        dst = _stage(ins_dir, src, name)
    except OSError as e:
        return {"ok": False, "error": f"复制失败：{e}"}
    r = paste_to_cad([dst])
    r["name"] = name
    return r
