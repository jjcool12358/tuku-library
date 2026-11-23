"""AutoCAD 进程内插入插件的本机客户端。"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import config


def _shared_dir() -> Path:
    root = os.environ.get("APPDATA") or os.environ.get("USERPROFILE") or str(config.DATA)
    return Path(root) / "XZRK-Tuku"


def _payload(items: list[dict], scale: float, rotation: float) -> dict:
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
    return {
        "items": [{"path": item["path"], "name": item.get("name", "")} for item in items],
        "scale": scale,
        "rotation": rotation,
    }


def insert(items: list[dict], scale: float = 1.0, rotation: float = 0.0) -> dict | None:
    """插件未加载时返回 None；已连接时返回插件的真实响应。"""
    try:
        settings = json.loads((_shared_dir() / "bridge.json").read_text(encoding="utf-8"))
        port = int(settings["port"])
        token = settings["token"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    body = json.dumps(
        _payload(items, scale, rotation), ensure_ascii=False
    ).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/insert", data=body, method="POST",
        headers={"Content-Type": "application/json", "X-Tuku-Token": token},
    )
    try:
        with urllib.request.urlopen(req, timeout=2.0) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            result = json.loads(exc.read().decode("utf-8"))
        except Exception:
            result = {"ok": False, "error": f"CAD 插件返回 HTTP {exc.code}"}
        result["connected"] = True
        return result
    except (OSError, ValueError):
        return None
    result["connected"] = True
    return result


def _write_pending(payload: dict) -> Path:
    shared = _shared_dir()
    shared.mkdir(parents=True, exist_ok=True)
    pending = shared / "pending-insert.json"
    temporary = shared / "pending-insert.json.tmp"
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, pending)
    return pending


def load_and_insert(items: list[dict], scale: float = 1.0, rotation: float = 0.0) -> dict:
    """首次通过 NETLOAD 装载插件，插件初始化后直接消费本次插入任务。"""
    from . import cad

    wins = cad.find_cad_windows()
    if not wins:
        return {"ok": False, "error": "未检测到正在运行的 AutoCAD 窗口"}
    hwnd, title = wins[0]
    executable = cad._exe_of_window(hwnd)
    match = re.search(r"autocad\s+(\d{4})", executable, re.IGNORECASE)
    version = int(match.group(1)) if match else 0
    if version >= 2025:
        flavor = "net8"
    elif version >= 2020:
        flavor = "net48"
    else:
        return {"ok": False, "error": "当前 CAD 版本使用兼容插入模式"}
    dll = config.BASE / "插件" / flavor / "TukuBridge.dll"
    if not dll.exists():
        return {"ok": False, "error": f"缺少 CAD 插件：{dll}"}

    pending = _write_pending(_payload(items, scale, rotation))
    try:
        ok, title = cad.activate_cad()
        if not ok:
            pending.unlink(missing_ok=True)
            return {"ok": False, "error": "无法激活 AutoCAD 窗口"}
        cad._press(cad._VK_ESCAPE)
        time.sleep(0.1)
        cad._press(cad._VK_ESCAPE)
        time.sleep(0.15)
        expression = f'(command "_.NETLOAD" "{str(dll).replace(chr(92), "/")}")'
        if not cad.paste_text_to_command(expression):
            cad.type_text(expression)
        cad._press(cad._VK_RETURN)
        return {"ok": True, "doc": title, "plugin": str(dll)}
    except Exception as exc:
        pending.unlink(missing_ok=True)
        return {"ok": False, "error": f"加载 CAD 插件失败：{exc}"}
