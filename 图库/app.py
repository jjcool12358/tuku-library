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

from core import cad, cad_bridge, config, db, ingest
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

@app.get("/api/items")
def api_items():
    q = request.args.get("q", "").strip()
    cat = request.args.get("cat", type=int)
    rows = db.list_blocks(q=q, category_id=cat, limit=1000)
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
    native = cad_bridge.insert(items, scale, rotation)
    if native and native.get("ok"):
        payload = cad_bridge._payload(items, scale, rotation)
        cad.activate_cad()
        log({"type": "edit", "msg": f"已通过 CAD 插件发送 {len(items)} 个图块，等待点取插入点"})
        return jsonify({"ok": True, "n": len(items), "mode": "insert",
                        "transport": "plugin", "scale": payload["scale"],
                        "rotation": payload["rotation"]})
    if native and native.get("connected"):
        return jsonify({"ok": False, "error": native.get("error", "CAD 插件插入失败")}), 409
    if native is None:
        loading = cad_bridge.load_and_insert(items, scale, rotation)
        if loading.get("ok"):
            log({"type": "edit", "msg": "正在加载 CAD 插入插件，本次任务将在加载后自动继续"})
            return jsonify({"ok": True, "n": len(items), "mode": "setup",
                            "doc": loading["doc"]})

    # 单个：理正式 INSERT（-INSERT 预设比例/旋转，点基点即完成）。
    # 注：剪贴板粘贴方式（Ctrl+V）会让部分 AutoCAD（含探索者校审版）弹
    # 「一次仅能放置一个文件」对话框，故统一走命令行 -INSERT。
    if len(items) == 1:
        print(f"[insert] 单块插入 {items[0]['name']} scale={scale} rot={rotation}", flush=True)
        r = cad.insert_via_command(items[0], scale, rotation)
        print(f"[insert] insert_via_command 返回 {r}", flush=True)
        if r.get("ok"):
            log({"type": "edit",
                 "msg": f"已向 CAD 发送插入「{r['name']}」（比例 {r['scale']}、旋转 {r['rotation']}°），等待点取插入点"})
            return jsonify({"ok": True, "n": 1, "mode": "insert",
                            "name": r["name"], "doc": r["doc"],
                            "scale": r["scale"], "rotation": r["rotation"]})

    # 多个：XZDC 队列循环
    q = cad.queue_for_insert(items)
    r = cad.send_insert_command()
    if r.get("ok"):
        log({"type": "edit", "msg": f"已把 {q['queued']} 个图块送入 CAD（XZDC），等待逐个点取插入点"})
        return jsonify({**q, "mode": "xzdc", "doc": r["doc"]})
    log({"type": "edit", "msg": f"已放入待插入队列 {q['queued']} 个（未检测到 CAD 窗口）"})
    return jsonify({**q, "mode": "manual",
                    "hint": f"{r.get('error', '')}。块已放入待插入队列，请打开 CAD 后输入 XZDC"})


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
        log({"type": "scan", "msg": f"扫描完成：成功 {r['ok']}，重复 {r['duplicate']}，失败 {r['error']}"})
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
    """建库、起目录监听。返回 False 表示本进程无需启动服务（端口已被占用）。

    窗口版和浏览器版共用：两者都要先确认服务在跑，再各自决定怎么展示界面。
    """
    if _port_in_use(PORT):
        return False
    config.ensure_dirs()
    db.init()
    w = Watcher(on_event=log)
    w.start()
    log({"type": "boot", "msg": f"图库已启动，入库目录 {config.inbox_path()}"})
    print(f"图库服务已启动: http://127.0.0.1:{PORT}")
    print(f"入库目录: {config.inbox_path()}")
    return True


def run_server() -> None:
    """阻塞式启动 Flask（前台线程或主线程调用）。"""
    app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False, threaded=True)


def start_server_background() -> None:
    """在后台线程里启动 Flask（窗口版用：主线程留给原生窗口）。"""
    threading.Thread(target=run_server, daemon=True, name="tuku-flask").start()


def main():
    """浏览器版入口：起服务 + 自动开浏览器。行为与改造前一致。"""
    _redirect_stdout_to_log()

    # 单实例：端口已被占用说明服务已在跑，直接开浏览器
    if not init_services():
        print("图库服务已在运行，直接打开浏览器。")
        _open_browser()
        return

    threading.Thread(target=_open_browser, daemon=True).start()
    run_server()


if __name__ == "__main__":
    main()
