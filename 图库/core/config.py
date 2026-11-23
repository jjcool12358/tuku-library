"""路径与运行配置。

原则：整个程序目录可拷走即用，data 跟着走（用户明确要求"库就放在软件目录"）。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def app_dir() -> Path:
    """程序根目录。

    开发时 = 图库\\（本文件在 core\\ 下，取上一级）；
    打包后 = exe 所在目录（sys.frozen 时 __file__ 指向 _internal，改用 sys.executable）。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent          # 图库\


BASE = app_dir()
DATA = BASE / "data"
FILES = DATA / "files"                                  # 托管副本（按哈希分两级）
THUMBS = DATA / "thumbs"
TMP = DATA / "tmp"
DB_PATH = DATA / "library.db"
CONFIG_PATH = DATA / "config.json"
WEB_DIR = BASE / "web"

DEFAULT_INBOX = DATA / "inbox"

# 入库时认的扩展名
DWG_EXT = {".dwg"}
DXF_EXT = {".dxf"}
CAD_EXT = DWG_EXT | DXF_EXT
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
SUPPORTED_EXT = CAD_EXT | IMAGE_EXT

THUMB_PX = 512          # 网格小图
THUMB_BIG_PX = 1024      # 详情/悬停大图（清晰）


def ensure_dirs() -> None:
    for d in (DATA, FILES, THUMBS, TMP):
        d.mkdir(parents=True, exist_ok=True)


def load_config() -> dict:
    """读 data/config.json，缺省值兜底。"""
    cfg = {"inbox": "", "accoreconsole": ""}
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    return cfg


def save_config(cfg: dict) -> None:
    ensure_dirs()
    CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def shared_inbox_file() -> Path | None:
    """CAD 端 lsp 与图库程序共用的入库目录配置文件。

    放在 %APPDATA%\\XZRK-Tuku\\inbox.txt：双方都能用系统环境变量 APPDATA 定位，
    不依赖程序目录位置（图库拷到哪都能对上）。lsp 的 (setenv) 只写 AutoCAD 自己的
    注册表 profile，Python 读不到，所以改用这个文件做跨进程同步。
    """
    appdata = os.environ.get("APPDATA") or os.environ.get("USERPROFILE")
    if not appdata:
        return None
    return Path(appdata) / "XZRK-Tuku" / "inbox.txt"


def save_inbox_shared(path: str) -> None:
    """把入库目录写进共享文件，让 CAD 端 lsp 立刻读得到。"""
    sf = shared_inbox_file()
    if not sf:
        return
    sf.parent.mkdir(parents=True, exist_ok=True)
    sf.write_text(str(path), encoding="utf-8")


def inbox_path() -> Path:
    """入库目录：环境变量 XZRK_INBOX（开发调试）→ 共享文件（lsp 与图库共用）
    → config.json → 默认 data/inbox。"""
    env = os.environ.get("XZRK_INBOX", "").strip()
    if env:
        return Path(env)
    sf = shared_inbox_file()
    if sf and sf.exists():
        v = sf.read_text(encoding="utf-8", errors="ignore").strip()
        if v:
            return Path(v)
    cfg = load_config().get("inbox", "").strip()
    if cfg:
        return Path(cfg)
    return DEFAULT_INBOX


def db_storage_path(rel: str) -> Path:
    return DATA / rel
