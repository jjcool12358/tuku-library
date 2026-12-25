"""图库程序本地服务。

启动：python app.py  ->  浏览器打开 http://127.0.0.1:8766
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory, abort

from core import cad, config, db, ingest
from core.watcher import Watcher

BASE = config.app_dir()
PORT = 8766

app = Flask(__name__, static_folder=str(BASE / "web"), static_url_path="")
events: deque = deque(maxlen=80)
scan_lock = threading.Lock()


def log(ev: dict) -> None:
    ev["ts"] = time.strftime("%H:%M:%S")
    events.appendleft(ev)


# ---------------- 页面 ----------------

@app.get("/")
def index():
    resp = send_from_directory(BASE / "web", "index.html")
    # 页面每次都用磁盘最新版：改代码后用户刷新就能看到，不用清缓存
    resp.headers["Cache-Control"] = "no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp


@app.get("/thumb/<path:rel>")
def thumb(rel: str):
    p = (config.DATA / rel).resolve()
    if not str(p).startswith(str(config.THUMBS.resolve())) or not p.exists():
        abort(404)
    return send_from_directory(p.parent, p.name, max_age=86400)


# ---------------- API ----------------

@app.get("/api/health")
def api_health():
    """本机自检：服务跑在哪个桌面、能不能操作你的 CAD。

    「明明开着 CAD 却提示未找到」几乎都是服务跑在别的桌面（沙箱/会话）上，
    这个接口让启动器一眼看出来。
    """
    desk = cad._current_desktop_name()
    return jsonify({"ok": True, "desktop": desk,
                    # 正常双击启动时线程就在 WinSta0\Default，能看见并操作你的 CAD
                    "cad_desktop_ok": desk == "Default",
                    "pid": os.getpid()})


@app.get("/api/items")
def api_items():
    q = request.args.get("q", "").strip()
    cat = request.args.get("cat", type=int)
    sort = request.args.get("sort", "newest").strip() or "newest"
    rows = db.list_blocks(q=q, category_id=cat, sort=sort, limit=1000)
    return jsonify([dict(r) for r in rows])


@app.get("/api/items/<int:bid>")
def api_item(bid: int):
    row = db.get_block(bid)
    if not row:
        abort(404)
    return jsonify(dict(row))


@app.patch("/api/items/<int:bid>")
def api_update(bid: int):
    data = request.get_json(force=True, silent=True) or {}
    try:
        if "display_name" in data:
            db.rename_block(bid, data["display_name"])
        if "category_id" in data:
            db.set_category(bid, data["category_id"] or None)
        if "note" in data:
            db.set_note(bid, data["note"])
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    log({"type": "edit", "msg": f"已更新 #{bid}"})
    return jsonify({"ok": True})


@app.post("/api/bulk")
def api_bulk():
    data = request.get_json(force=True, silent=True) or {}
    ids = [int(i) for i in data.get("ids", [])]
    if not ids:
        return jsonify({"ok": False, "error": "没有选中项"}), 400
    if data.get("action") == "category":
        n = db.move_to_category(ids, data.get("category_id") or None)
        log({"type": "edit", "msg": f"已把 {n} 项移到「{data.get('category_name', '')}」"})
    elif data.get("action") == "rename":
        renames = [(int(r["id"]), r.get("name") or "") for r in data.get("renames", [])]
        if not renames:
            return jsonify({"ok": False, "error": "重命名列表为空"}), 400
        n = db.rename_blocks(renames)
        log({"type": "edit", "msg": f"已批量重命名 {n} 项"})
    elif data.get("action") == "delete":
        n = db.delete_blocks(ids)
        log({"type": "edit", "msg": f"已把 {n} 条记录移入回收站（可恢复）"})
    else:
        return jsonify({"ok": False, "error": "未知操作"}), 400
    return jsonify({"ok": True, "n": n})


@app.post("/api/cad-ingest")
def api_cad_ingest():
    """切换到 AutoCAD 前台并启动 XZRK 框选入库命令。"""
    try:
        inbox = config.inbox_path()
        try:
            inbox.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        config.save_inbox_shared(str(inbox))
        r = cad.start_xzrk_in_cad()
        if r.get("ok"):
            log({"type": "edit", "msg": "已切到 CAD 并启动 XZRK：请框选要入库的大样"})
            return jsonify({"ok": True, "doc": r.get("doc", "")})
        log({"type": "error", "msg": f"启动入库失败：{r.get('error', '未知原因')}"})
        return jsonify({"ok": False, "error": r.get("error", "启动入库失败")}), 409
    except Exception as e:  # noqa: BLE001
        import traceback
        tb = traceback.format_exc()
        print(f"[cad-ingest] 未捕获异常:\n{tb}", flush=True)
        log({"type": "error", "msg": f"启动入库异常：{type(e).__name__}: {e}"})
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.post("/api/insert")
def api_insert():
    """插入入口：整体 try 兜底，任何异常都返回 JSON（含 traceback 写日志），
    绝不让 werkzeug 因 stderr 无效而静默断连（前端就报「failed to fetch」）。"""
    try:
        return _do_insert()
    except Exception as e:  # noqa: BLE001
        import traceback
        tb = traceback.format_exc()
        print(f"[insert] 未捕获异常:\n{tb}", flush=True)
        log({"type": "error", "msg": f"插入异常：{type(e).__name__}: {e}"})
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


def _do_insert():
    """把选中的块插入 CAD。

    优先由 CAD 进程内插件执行原生 INSERT，单个和批量共用同一通道。
    老版本 CAD 或插件不可用时保留原有兼容通道。
    """
    data = request.get_json(force=True, silent=True) or {}
    ids = [int(i) for i in data.get("ids", [])]
    if not ids:
        return jsonify({"ok": False, "error": "没有选中项"}), 400
    items = []
    for i in ids:
        row = db.get_block(i)
        if not row:
            continue
        path = config.db_storage_path(row["rel_path"])
        if not path.exists():
            return jsonify({"ok": False, "error": f"文件缺失：{row['rel_path']}"}), 400
        items.append({
            "path": str(path),
            "name": row["display_name"] or row["block_name"] or f"block{i}",
            "w": row["bbox_w"],
        })
    if not items:
        return jsonify({"ok": False, "error": "条目不存在"}), 400

    scale = data.get("scale", 1.0)
    rotation = data.get("rotation", 0.0)

    # 主路径：理正式命令行。
    # 一条 (command "_.insert" "块名=路径") 整段粘贴进命令行，点一下位置即落块。
    # 不做「先试进程内插件」——插件监听端口在本机起不来，每次都要先失败再回退，
    # 反而拖慢并让表现不稳定。
    if len(items) == 1:
        print(f"[insert] 单块插入 {items[0]['name']} scale={scale} rot={rotation}", flush=True)
        r = cad.insert_via_command(items[0], scale, rotation)
        print(f"[insert] insert_via_command 返回 {r}", flush=True)
        if r.get("ok"):
            log({"type": "edit",
                 "msg": f"已切到 CAD：请点一下插入位置，「{r['name']}」随即落块（比例 {r['scale']}、旋转 {r['rotation']}°）"})
            return jsonify({"ok": True, "n": 1, "mode": "insert",
                            "name": r["name"], "doc": r["doc"],
                            "scale": r["scale"], "rotation": r["rotation"]})
        log({"type": "error", "msg": f"插入失败：{r.get('error', '未知原因')}"})
        return jsonify({"ok": False, "error": r.get("error", "插入失败")}), 409

    # 多个：同样合成一条命令，一个接一个点位置
    print(f"[insert] 批量插入 {len(items)} 块 scale={scale} rot={rotation}", flush=True)
    r = cad.insert_many_via_command(items, scale, rotation)
    print(f"[insert] insert_many_via_command 返回 {r.get('ok')}", flush=True)
    if r.get("ok"):
        log({"type": "edit", "msg": f"已切到 CAD：逐个点取 {len(items)} 个插入位置"})
        return jsonify({"ok": True, "n": len(items), "mode": "insert",
                        "names": r["names"], "doc": r["doc"],
                        "scale": r["scale"], "rotation": r["rotation"]})
    log({"type": "error", "msg": f"插入失败：{r.get('error', '未知原因')}"})
    return jsonify({"ok": False, "error": r.get("error", "插入失败")}), 409


@app.get("/api/categories")
def api_categories():
    return jsonify([dict(r) for r in db.list_categories()])


@app.post("/api/categories")
def api_create_category():
    data = request.get_json(force=True, silent=True) or {}
    parent_id = data.get("parent_id") or None
    try:
        cid = db.create_category(data.get("name", ""), parent_id=parent_id)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    log({"type": "edit", "msg": f"新增分类「{data.get('name', '').strip()}」"})
    return jsonify({"ok": True, "id": cid})


@app.patch("/api/categories/<int:cid>")
def api_rename_category(cid: int):
    data = request.get_json(force=True, silent=True) or {}
    try:
        if "name" in data:
            db.rename_category(cid, data.get("name", ""))
        if "parent_id" in data:
            db.move_category(cid, data.get("parent_id") or None)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    log({"type": "edit", "msg": f"分类已更新「{data.get('name', '').strip() or cid}」"})
    return jsonify({"ok": True})


@app.delete("/api/categories/<int:cid>")
def api_delete_category(cid: int):
    try:
        n = db.delete_category(cid)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    log({"type": "edit", "msg": f"已删除分类，{n} 个图块变为未分类，子分类已上移"})
    return jsonify({"ok": True, "n": n})


@app.get("/api/stats")
def api_stats():
    s = db.stats()
    s["inbox"] = str(config.inbox_path())
    s["inbox_exists"] = config.inbox_path().exists()
    return jsonify(s)


@app.get("/api/engine")
def api_engine():
    cfg = config.load_config()
    exe = cad.find_accoreconsole(cfg.get("accoreconsole", ""))
    return jsonify({"found": bool(exe), "path": str(exe) if exe else ""})


@app.get("/api/events")
def api_events():
    return jsonify(list(events))


@app.get("/api/inbox")
def api_inbox():
    p = config.inbox_path()
    return jsonify({"path": str(p), "exists": p.exists(),
                    "files": len([f for f in p.iterdir()]) if p.exists() else 0})


@app.post("/api/inbox")
def api_set_inbox():
    data = request.get_json(force=True, silent=True) or {}
    p = (data.get("path") or "").strip()
    if not p:
        return jsonify({"ok": False, "error": "路径为空"}), 400
    path = Path(p)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    cfg = config.load_config()
    cfg["inbox"] = str(path)
    config.save_config(cfg)
    config.save_inbox_shared(str(path))
    log({"type": "config", "msg": f"入库目录已设为 {path}"})
    return jsonify({"ok": True, "path": str(path)})


@app.post("/api/open-inbox")
def api_open_inbox():
    p = config.inbox_path()
    p.mkdir(parents=True, exist_ok=True)
    try:
        os.startfile(str(p))  # noqa: S606
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True})


@app.post("/api/scan")
def api_scan():
    """手动扫一遍（首次导入历史文件时用）。"""
    if not scan_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "已有任务在跑"}), 409
    try:
        cfg = config.load_config()
        exe = cad.find_accoreconsole(cfg.get("accoreconsole", ""))
        t0 = time.time()
        r = ingest.scan(config.inbox_path(), exe)
        r["seconds"] = round(time.time() - t0, 1)
        restored = r.get("restored", 0)
        restored_msg = f"，恢复 {restored}" if restored else ""
        log({"type": "scan", "msg": f"扫描完成：成功 {r['ok']}，重复 {r['duplicate']}{restored_msg}，失败 {r['error']}"})
        return jsonify({"ok": True, **{k: v for k, v in r.items() if k != "items"}})
    finally:
        scan_lock.release()


@app.get("/api/deleted")
def api_deleted():
    return jsonify([dict(r) for r in db.list_deleted_blocks()])


@app.post("/api/recycle")
def api_recycle():
    data = request.get_json(force=True, silent=True) or {}
    ids = [int(i) for i in data.get("ids", [])]
    action = data.get("action")
    if not ids:
        return jsonify({"ok": False, "error": "没有选中项"}), 400
    if action == "restore":
        n = db.restore_blocks(ids)
        log({"type": "edit", "msg": f"已从回收站恢复 {n} 条记录"})
    elif action == "purge":
        n = db.purge_blocks(ids)
        log({"type": "edit", "msg": f"已彻底删除 {n} 条记录（磁盘文件保留）"})
    else:
        return jsonify({"ok": False, "error": "未知操作"}), 400
    return jsonify({"ok": True, "n": n})


@app.post("/api/regenerate-thumbs")
def api_regenerate_thumbs():
    if not scan_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "已有任务在跑"}), 409
    try:
        cfg = config.load_config()
        exe = cad.find_accoreconsole(cfg.get("accoreconsole", ""))
        r = ingest.regenerate_previews(exe)
        log({"type": "scan",
             "msg": f"已重新生成预览图：成功 {r['ok']}，跳过 {r['skip']}，失败 {r['error']}"})
        return jsonify({"ok": True, **r})
    finally:
        scan_lock.release()


@app.post("/api/upload")
def api_upload():
    """拖文件进窗口时用：直接放进 inbox 再入库。"""
    files = request.files.getlist("files")
    if not files:
        return jsonify({"ok": False, "error": "没有文件"}), 400
    inbox = config.inbox_path()
    inbox.mkdir(parents=True, exist_ok=True)
    n = 0
    for f in files:
        name = Path(f.filename or "").name
        if Path(name).suffix.lower() not in config.SUPPORTED_EXT:
            continue
        f.save(str(inbox / name))
        n += 1
    return jsonify({"ok": True, "n": n})


def _open_browser():
    """等服务起来再开浏览器（延迟 1 秒）。"""
    import webbrowser

    time.sleep(1.0)
    try:
        webbrowser.open(f"http://127.0.0.1:{PORT}")
    except Exception:  # noqa: BLE001
        pass


def _port_in_use(port: int) -> bool:
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        s.close()
        return False
    except OSError:
        return True


def _redirect_stdout_to_log():
    """打包版（windowed）下 sys.stdout/stderr 可能是 None 或指向无效句柄，
    print / werkzeug 打印 traceback 会崩或静默丢失——表现就是 insert 请求
    「Empty reply from server」、前端「failed to fetch」，且没有任何日志。
    所以打包版一律重定向到 data/server.log（不依赖 stdout is None 判断），
    行缓冲保证异常能立刻落盘，便于定位。"""
    import sys as _sys

    if not getattr(_sys, "frozen", False):
        return  # 开发版有控制台，不动
    try:
        config.DATA.mkdir(parents=True, exist_ok=True)
        _f = open(config.DATA / "server.log", "a", encoding="utf-8", buffering=1)  # noqa: SIM115
    except OSError:
        return
    _sys.stdout = _f
    _sys.stderr = _f


def init_services() -> bool:
    """建库、起目录监听。返回 False 表示本进程不用起服务（端口已被占用）。"""
    if _port_in_use(PORT):
        return False
    config.ensure_dirs()
    cad.unblock_plugins()
    db.init()
    w = Watcher(on_event=log, lock=scan_lock)
    w.start()
    log({"type": "boot", "msg": f"图库已启动，入库目录 {config.inbox_path()}"})
    print(f"图库服务已启动: http://127.0.0.1:{PORT}")
    print(f"入库目录: {config.inbox_path()}")
    return True


def run_server() -> None:
    """阻塞式启动 Flask（前台线程或主线程调用）。"""
    app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False, threaded=True)


def start_server_background() -> threading.Thread:
    """在后台线程里启动 Flask（窗口版用：主线程留给原生窗口）。"""
    t = threading.Thread(target=run_server, daemon=True, name="tuku-flask")
    t.start()
    return t


def _focus_existing_page() -> bool:
    """已经有图库页面开着就把它提到最前，不再开新的。返回是否找到。

    浏览器窗口标题带着当前标签页的名字（「结构图库」），所以只要页面在前台，
    重复双击 启动.bat 就只是把那个窗口拎出来，而不是越开越多。
    """
    try:
        import win32gui
    except ImportError:
        return False
    sw_restore = 9

    found: list[int] = []

    def cb(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return
            if "结构图库" in (win32gui.GetWindowText(hwnd) or ""):
                found.append(hwnd)
        except Exception:  # noqa: BLE001
            return

    try:
        win32gui.EnumWindows(cb, None)
        if not found:
            return False
        hwnd = found[0]
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, sw_restore)
        win32gui.SetForegroundWindow(hwnd)
        return True
    except Exception:  # noqa: BLE001
        return False


def _health(port: int) -> dict | None:
    """问一下本机这个端口上的图库：它跑在哪个桌面。没有该接口返回 None。"""
    import json as _json
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1.5) as r:
            return _json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _usable_service(port: int) -> dict | None:
    """这个端口上的图库能不能正常用（跑在交互桌面上、能操作 CAD）。能用返回它的自检信息。"""
    info = _health(port)
    if info and info.get("cad_desktop_ok"):
        return info
    return None


def _looks_like_tuku(port: int) -> bool:
    """这个端口上是不是「图库」——用于识别没带自检接口的旧版本实例。"""
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1.5) as r:
            html = r.read().decode("utf-8", "ignore")
        return "结构图库" in html
    except Exception:  # noqa: BLE001
        return False


def _listen_pid(port: int) -> int:
    """哪个进程在听这个端口。拿不到就返回 0。"""
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True, text=True, timeout=8,
            creationflags=0x08000000 if os.name == "nt" else 0,
        ).stdout or ""
    except Exception:  # noqa: BLE001
        return 0
    tail = f":{port}"
    for line in out.splitlines():
        cols = line.split()
        if len(cols) < 5 or "LISTENING" not in line.upper():
            continue
        if cols[1].endswith(tail):
            try:
                return int(cols[-1])
            except ValueError:
                return 0
    return 0


def _is_own_python(pid: int) -> bool:
    """这个 PID 是不是本项目自带运行时跑起来的 Python。

    只关自己的进程：可执行文件必须落在本项目 .runtime 里，
    绝不碰别人的程序。
    """
    if pid <= 0:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = wintypes.HANDLE
        h = k32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            size = wintypes.DWORD(32768)
            buf = ctypes.create_unicode_buffer(size.value)
            if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return False
            exe = Path(buf.value).resolve()
        finally:
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        return False
    if exe.name.lower() not in ("python.exe", "pythonw.exe"):
        return False
    runtime = (BASE.parent / ".runtime").resolve()
    try:
        return exe.is_relative_to(runtime)
    except Exception:  # noqa: BLE001
        return False


def _close_stale(port: int) -> int:
    """端口上跑着旧代码的图库就关掉它，返回被关掉的 PID。

    旧版实例没有 /api/health，页面会一直停在上一次的老逻辑上，
    看到的就是「启动开 3 个页面、插入还是不行」。确认是本项目自己的
    Python 进程、并且确实在监听这个端口，才动手。
    """
    pid = _listen_pid(port)
    if not _is_own_python(pid):
        return 0
    try:
        os.kill(pid, 9)
    except OSError:
        return 0
    time.sleep(0.6)
    print(f"已关掉占着端口 {port} 的旧版图库（PID {pid}），换用当前版本。", flush=True)
    return pid


def locate(span: int = 20) -> tuple[str, int, dict | None]:
    """决定这次该打开哪个地址。返回 (动作, 端口, 自检信息)。

    open    — 已经有能用的图库，打开它的页面
    start   — 从一个空闲端口起一份
    broken  — 端口上是真正的图库，但它跑在看不见 CAD 的桌面上；不新开、只提示
    full    — 端口段都被占

    先整段扫一遍找「能用的」，再决定要不要新起：否则一旦上次起了 8767，
    这次 8766 刚好空出来，就会又起一个，页面还是越开越多。
    扫到旧版本（没有自检接口、但确实跑着本项目）就先关掉它，
    免得你一直对着一个不会更新的旧页面。
    """
    for _ in range(2):
        first_free = 0
        broken: tuple[int, dict] | None = None
        stale: list[int] = []
        for port in range(PORT, PORT + span):
            if not _port_in_use(port):
                if not first_free:
                    first_free = port
                continue
            info = _health(port)
            if not info:
                if _looks_like_tuku(port):
                    stale.append(port)
                continue
            if info.get("cad_desktop_ok"):
                return "open", port, info
            if broken is None:
                broken = (port, info)
        if stale:
            closed = [p for p in stale if _close_stale(p)]
            if closed:
                continue  # 关掉了旧实例，重扫一遍再决定（通常 8766 就空出来了）
        if broken:
            return "broken", broken[0], broken[1]
        if first_free:
            return "start", first_free, None
        return "full", 0, None
    return "full", 0, None


def _start_here(port: int) -> str:
    """在当前端口起服务并打开唯一那个页面（阻塞到服务退出）。"""
    global PORT
    PORT = port
    init_services()
    threading.Thread(target=_open_browser, daemon=True).start()
    run_server()


def main() -> int:
    """浏览器版入口：确保有一个「能用」的图库服务，然后只打开一个页面。

    重复双击不会开出多个服务/多个页面：
    - 已经有能用的图库 → 把它的页面提到最前，不新开；
    - 端口被旧版本/别的程序占着 → 换一个空闲端口自己起（只此一次）；
    - 端口上是自己的图库、但跑在后台桌面（看不见 CAD）→ 只提示怎么处理，不再新开。
    """
    global PORT
    _redirect_stdout_to_log()

    action, port, info = locate()
    if action == "full":
        print(f"端口 {PORT}~{PORT + 19} 都被占用了，请先关掉多余的图库进程。")
        return 2
    if action == "broken":
        print("图库已经在一个看不到 AutoCAD 的后台里跑着，插入会一直失败。")
        print(f"请关掉那个进程（PID {info.get('pid', '?')}）后，重新双击 启动.bat。")
        return 2
    if action == "open":
        PORT = port
        print(f"图库已经在运行（http://127.0.0.1:{port}）。")
        if not _focus_existing_page():
            _open_browser()  # 页面在后台标签里时按标题找不到窗口，补开一个
        return 0

    if port != PORT:
        print(f"原端口 {PORT} 被旧版本占着，改用 {port} 启动。")
    _start_here(port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
