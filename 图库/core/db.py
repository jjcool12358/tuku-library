"""SQLite 数据层。

规模按 1000 条设计，所以不做 FTS5/游标分页——全量进内存模糊匹配足够快，
真正要守住的是表结构：块与文件分离、多对多分类、改名只改字段不动磁盘文件。
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from . import config

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS assets (
  id            INTEGER PRIMARY KEY,
  storage_mode  TEXT NOT NULL DEFAULT 'managed',
  abs_path      TEXT,                       -- 引用模式的原路径（溯源用）
  rel_path      TEXT NOT NULL,              -- 库内相对路径 data/files/...
  display_name  TEXT NOT NULL,
  ext           TEXT NOT NULL,
  byte_size     INTEGER NOT NULL DEFAULT 0,
  mtime         INTEGER,
  content_hash  TEXT NOT NULL,              -- 物理文件 sha256（存储/路径用）
  semantic_hash TEXT,                       -- DXF CAD 内容指纹（去重用）
  kind          TEXT NOT NULL DEFAULT 'cad',-- cad/image/other
  status        TEXT NOT NULL DEFAULT 'ok', -- ok/missing/error
  error         TEXT,
  note          TEXT,
  created_at    INTEGER NOT NULL,
  updated_at    INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_assets_hash ON assets(content_hash);

CREATE TABLE IF NOT EXISTS blocks (
  id            INTEGER PRIMARY KEY,
  asset_id      INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
  block_name    TEXT NOT NULL,              -- DXF 内原始块名，溯源用
  display_name  TEXT NOT NULL,              -- 可编辑显示名，与磁盘文件名解耦
  unit          TEXT,
  layer         TEXT NOT NULL DEFAULT '0',
  is_dynamic    INTEGER NOT NULL DEFAULT 0,
  entity_count  INTEGER,
  bbox_w        REAL,
  bbox_h        REAL,
  thumb_rel     TEXT,                       -- data/thumbs/xx/hash.png
  category_id   INTEGER REFERENCES categories(id) ON DELETE SET NULL,
  source        TEXT,                       -- xzrk / 手动导入
  source_dwg    TEXT,                       -- 来源 DWG 文件名（溯源用）
  batch_index   INTEGER,                    -- 批量入库序号（先行后列，从左往右）
  deleted_at    INTEGER,                    -- 非空=已移入回收站（软删除，可恢复）
  created_at    INTEGER NOT NULL,
  updated_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_blocks_asset ON blocks(asset_id);
CREATE INDEX IF NOT EXISTS idx_blocks_cat   ON blocks(category_id);

CREATE TABLE IF NOT EXISTS categories (
  id            INTEGER PRIMARY KEY,
  name          TEXT NOT NULL,
  parent_id     INTEGER REFERENCES categories(id) ON DELETE CASCADE,
  sort_order    INTEGER NOT NULL DEFAULT 0,
  UNIQUE(parent_id, name)
);

-- 文件处理台账：同一路径同一 mtime 只处理一次
CREATE TABLE IF NOT EXISTS file_state (
  path          TEXT PRIMARY KEY,
  size          INTEGER,
  mtime         REAL,
  asset_id      INTEGER,
  processed_at  INTEGER
);
"""

# 结构专业初始分类（用户可改名/增删，后续在界面上编辑）
SEED_CATEGORIES = [
    (1, "基础", None, 10),
    (2, "柱", None, 20),
    (3, "梁", None, 30),
    (4, "板", None, 40),
    (5, "墙", None, 50),
    (6, "楼梯", None, 60),
    (7, "节点详图", None, 70),
    (8, "人防", None, 80),
    (9, "其他", None, 90),
]


def connect() -> sqlite3.Connection:
    config.ensure_dirs()
    conn = sqlite3.connect(config.DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    # 同步盘上 WAL 会损坏数据库：检测到就退回 DELETE 模式
    if _on_sync_folder(config.DB_PATH):
        conn.execute("PRAGMA journal_mode=DELETE")
    return conn


def _on_sync_folder(p: Path) -> bool:
    s = str(p).lower()
    markers = ("onedrive", "dropbox", "坚果云", "nutstore", "googledrive", "\\\\")
    return any(m in s for m in markers)


def init() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        asset_cols = [r[1] for r in conn.execute("PRAGMA table_info(assets)")]
        if "semantic_hash" not in asset_cols:
            conn.execute("ALTER TABLE assets ADD COLUMN semantic_hash TEXT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_assets_semantic_hash "
            "ON assets(semantic_hash)"
        )
        cols = [r[1] for r in conn.execute("PRAGMA table_info(blocks)")]
        if "deleted_at" not in cols:
            conn.execute("ALTER TABLE blocks ADD COLUMN deleted_at INTEGER")
        if "source_dwg" not in cols:
            conn.execute("ALTER TABLE blocks ADD COLUMN source_dwg TEXT")
        if "batch_index" not in cols:
            conn.execute("ALTER TABLE blocks ADD COLUMN batch_index INTEGER")
        cur = conn.execute("SELECT COUNT(*) FROM categories")
        if cur.fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO categories(id,name,parent_id,sort_order) VALUES(?,?,?,?)",
                SEED_CATEGORIES,
            )
        conn.commit()
    finally:
        conn.close()


def now() -> int:
    return int(time.time())


# ---------------- 查询 ----------------

def list_blocks(q: str = "", category_id: int | None = None,
                sort: str = "newest", limit: int = 500,
                offset: int = 0) -> list[sqlite3.Row]:
    sql = """
        SELECT b.*, a.rel_path, a.ext, a.byte_size, a.abs_path, a.status AS asset_status,
               a.note AS note, c.name AS category_name
        FROM blocks b JOIN assets a ON a.id = b.asset_id
        LEFT JOIN categories c ON c.id = b.category_id
        WHERE b.deleted_at IS NULL
    """
    args: list = []
    if q:
        sql += """ AND (b.display_name LIKE ? OR b.block_name LIKE ?
                    OR c.name LIKE ? OR IFNULL(b.layer,'') LIKE ?
                    OR IFNULL(b.source_dwg,'') LIKE ? OR IFNULL(a.note,'') LIKE ?)"""
        like = f"%{q}%"
        args += [like, like, like, like, like, like]
    if category_id:
        ids = subtree_ids(category_id)
        marks = ",".join(["?"] * len(ids))
        sql += f" AND b.category_id IN ({marks})"
        args.extend(ids)
    if sort == "name":
        sql += (" ORDER BY CASE WHEN TRIM(b.display_name)='' THEN 1 ELSE 0 END, "
                "b.display_name COLLATE NOCASE ASC, b.id DESC")
    elif sort == "size":
        sql += " ORDER BY (IFNULL(b.bbox_w, 0) * IFNULL(b.bbox_h, 0)) DESC, b.id DESC"
    else:
        sql += (" ORDER BY b.created_at DESC, "
                "CASE WHEN b.batch_index IS NULL THEN 1 ELSE 0 END, "
                "b.batch_index ASC, b.id DESC")
    sql += " LIMIT ? OFFSET ?"
    args += [limit, offset]
    conn = connect()
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def get_block(block_id: int) -> sqlite3.Row | None:
    conn = connect()
    try:
        return conn.execute(
            """SELECT b.*, a.rel_path, a.ext, a.byte_size, a.abs_path,
                      a.content_hash, a.semantic_hash, a.note AS note,
                      c.name AS category_name
               FROM blocks b JOIN assets a ON a.id=b.asset_id
               LEFT JOIN categories c ON c.id=b.category_id
               WHERE b.id=? AND b.deleted_at IS NULL""", (block_id,)
        ).fetchone()
    finally:
        conn.close()


def subtree_ids(category_id: int) -> list[int]:
    """返回该分类及其全部后代的 id（多级文件夹树用）。"""
    conn = connect()
    try:
        rows = conn.execute("SELECT id, parent_id FROM categories").fetchall()
    finally:
        conn.close()
    children: dict = {}
    for r in rows:
        children.setdefault(r["parent_id"], []).append(r["id"])
    out: list[int] = []
    stack = [category_id]
    while stack:
        cid = stack.pop()
        out.append(cid)
        stack.extend(children.get(cid, []))
    return out


def list_categories() -> list[sqlite3.Row]:
    conn = connect()
    try:
        return conn.execute(
            """SELECT c.*, (SELECT COUNT(*) FROM blocks b
                              WHERE b.category_id=c.id AND b.deleted_at IS NULL) AS n
               FROM categories c ORDER BY c.sort_order, c.id"""
        ).fetchall()
    finally:
        conn.close()


# ---------------- 分类管理 ----------------

def create_category(name: str, parent_id: int | None = None) -> int:
    """新建分类，排到最后。重名抛 ValueError。"""
    name = (name or "").strip()
    if not name:
        raise ValueError("分类名不能为空")
    if len(name) > 30:
        raise ValueError("分类名太长（上限 30 字）")
    conn = connect()
    try:
        if parent_id is not None:
            p = conn.execute(
                "SELECT 1 FROM categories WHERE id=?", (parent_id,)
            ).fetchone()
            if not p:
                raise ValueError("上级分类不存在")
        row = conn.execute(
            "SELECT 1 FROM categories WHERE parent_id IS ? AND name=?",
            (parent_id, name),
        ).fetchone()
        if row:
            raise ValueError(f"已有同名分类「{name}」")
        cur = conn.execute(
            "INSERT INTO categories(name, parent_id, sort_order) VALUES(?,?,?)",
            (name, parent_id, (conn.execute("SELECT IFNULL(MAX(sort_order),0) FROM categories").fetchone()[0]) + 10),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def rename_category(category_id: int, name: str) -> None:
    name = (name or "").strip()
    if not name:
        raise ValueError("分类名不能为空")
    if len(name) > 30:
        raise ValueError("分类名太长（上限 30 字）")
    conn = connect()
    try:
        row = conn.execute("SELECT parent_id FROM categories WHERE id=?", (category_id,)).fetchone()
        if not row:
            raise ValueError("分类不存在")
        dup = conn.execute(
            "SELECT 1 FROM categories WHERE parent_id IS ? AND name=? AND id<>?",
            (row["parent_id"], name, category_id),
        ).fetchone()
        if dup:
            raise ValueError(f"已有同名分类「{name}」")
        conn.execute(
            "UPDATE categories SET name=? WHERE id=?", (name, category_id)
        )
        conn.commit()
    finally:
        conn.close()


def delete_category(category_id: int) -> int:
    """删分类，返回受影响（变为未分类）的块数。块本身不删；
    子分类不连坐，上移挂到被删分类的父级下。"""
    conn = connect()
    try:
        row = conn.execute(
            "SELECT parent_id FROM categories WHERE id=?", (category_id,)
        ).fetchone()
        if not row:
            raise ValueError("分类不存在")
        n = conn.execute(
            "SELECT COUNT(*) FROM blocks WHERE category_id=?", (category_id,)
        ).fetchone()[0]
        conn.execute(
            "UPDATE categories SET parent_id=? WHERE parent_id=?",
            (row["parent_id"], category_id),
        )
        conn.execute("DELETE FROM categories WHERE id=?", (category_id,))
        conn.commit()  # blocks.category_id ON DELETE SET NULL，块自动回到未分类
        return int(n)
    finally:
        conn.close()


def move_category(category_id: int, new_parent_id: int | None) -> None:
    """把分类移到另一个父级下（new_parent_id=None 表示提到顶级）。
    禁止移到自己或自己的后代下（成环）；同级重名抛 ValueError。"""
    if new_parent_id is not None:
        new_parent_id = int(new_parent_id)
        if new_parent_id == category_id:
            raise ValueError("不能移动到自己下面")
        if new_parent_id in subtree_ids(category_id):
            raise ValueError("不能移动到自己的子分类下面")
    conn = connect()
    try:
        row = conn.execute(
            "SELECT name, parent_id FROM categories WHERE id=?", (category_id,)
        ).fetchone()
        if not row:
            raise ValueError("分类不存在")
        if new_parent_id is not None:
            p = conn.execute(
                "SELECT 1 FROM categories WHERE id=?", (new_parent_id,)
            ).fetchone()
            if not p:
                raise ValueError("目标分类不存在")
        dup = conn.execute(
            "SELECT 1 FROM categories WHERE parent_id IS ? AND name=? AND id<>?",
            (new_parent_id, row["name"], category_id),
        ).fetchone()
        if dup:
            raise ValueError(f"目标下已有同名分类「{row['name']}」")
        conn.execute(
            "UPDATE categories SET parent_id=? WHERE id=?",
            (new_parent_id, category_id),
        )
        conn.commit()
    finally:
        conn.close()


def stats() -> dict:
    conn = connect()
    try:
        total = conn.execute(
            "SELECT COUNT(*) FROM blocks WHERE deleted_at IS NULL"
        ).fetchone()[0]
        unnamed = conn.execute(
            "SELECT COUNT(*) FROM blocks WHERE deleted_at IS NULL AND "
            "(TRIM(display_name)='' OR display_name LIKE 'XZRK%')"
        ).fetchone()[0]
        dup = conn.execute(
            "SELECT COUNT(*) FROM assets WHERE error='duplicate'"
        ).fetchone()[0]
        by_cat = {
            (r[0] if r[0] is not None else 0): r[1]
            for r in conn.execute(
                "SELECT category_id, COUNT(*) FROM blocks "
                "WHERE deleted_at IS NULL GROUP BY category_id"
            )
        }
        deleted = conn.execute(
            "SELECT COUNT(*) FROM blocks WHERE deleted_at IS NOT NULL"
        ).fetchone()[0]
        return {"total": total, "unnamed": unnamed, "duplicate": dup,
                "deleted": deleted, "by_cat": by_cat,
                "unclassified": by_cat.get(0, 0)}
    finally:
        conn.close()


def rename_block(block_id: int, name: str) -> None:
    """只改 DB 里的显示名，磁盘文件名永不变（路径被缩略图/去重/拖拽引用）。

    允许留空：空表示「未命名」，界面显示为「未命名 · 11-03 10:20」。
    """
    name = (name or "").strip()
    conn = connect()
    try:
        conn.execute(
            "UPDATE blocks SET display_name=?, updated_at=? WHERE id=?",
            (name, now(), block_id),
        )
        conn.commit()
    finally:
        conn.close()


def rename_blocks(renames: list[tuple[int, str]]) -> int:
    """批量改显示名。与 rename_block 同一条契约：只改 DB，不动磁盘文件。

    renames: [(block_id, new_name), ...]；空串表示回到「未命名」。
    """
    conn = connect()
    try:
        conn.executemany(
            "UPDATE blocks SET display_name=?, updated_at=? WHERE id=?",
            [(name.strip(), now(), bid) for bid, name in renames],
        )
        conn.commit()
        return len(renames)
    finally:
        conn.close()


def set_note(block_id: int, note: str) -> None:
    """更新图块关联资产的备注（图集号、适用工况等）。"""
    note = (note or "").strip()
    ts = now()
    conn = connect()
    try:
        row = conn.execute(
            "SELECT asset_id FROM blocks WHERE id=?", (block_id,)
        ).fetchone()
        if not row:
            return
        conn.execute(
            "UPDATE assets SET note=?, updated_at=? WHERE id=?",
            (note, ts, row["asset_id"]),
        )
        conn.execute(
            "UPDATE blocks SET updated_at=? WHERE id=?",
            (ts, block_id),
        )
        conn.commit()
    finally:
        conn.close()


def set_category(block_id: int, category_id: int | None) -> None:
    conn = connect()
    try:
        conn.execute(
            "UPDATE blocks SET category_id=?, updated_at=? WHERE id=?",
            (category_id, now(), block_id),
        )
        conn.commit()
    finally:
        conn.close()


def move_to_category(block_ids: list[int], category_id: int | None) -> int:
    conn = connect()
    try:
        conn.executemany(
            "UPDATE blocks SET category_id=?, updated_at=? WHERE id=?",
            [(category_id, now(), i) for i in block_ids],
        )
        conn.commit()
        return len(block_ids)
    finally:
        conn.close()


def delete_blocks(block_ids: list[int]) -> int:
    """软删除：把记录移入回收站（磁盘文件与数据库行都保留，可恢复）。"""
    ts = now()
    conn = connect()
    try:
        conn.executemany(
            "UPDATE blocks SET deleted_at=?, updated_at=? WHERE id=? AND deleted_at IS NULL",
            [(ts, ts, i) for i in block_ids],
        )
        conn.commit()
        return len(block_ids)
    finally:
        conn.close()


def list_deleted_blocks() -> list[sqlite3.Row]:
    """回收站列表：按删除时间倒序。"""
    conn = connect()
    try:
        return conn.execute(
            """SELECT b.*, a.rel_path, a.ext, a.byte_size, a.abs_path,
                       a.note AS note, c.name AS category_name
                FROM blocks b JOIN assets a ON a.id = b.asset_id
                LEFT JOIN categories c ON c.id = b.category_id
                WHERE b.deleted_at IS NOT NULL
                ORDER BY b.deleted_at DESC, b.id DESC"""
        ).fetchall()
    finally:
        conn.close()


def restore_blocks(block_ids: list[int]) -> int:
    """从回收站恢复。"""
    ts = now()
    conn = connect()
    try:
        conn.executemany(
            "UPDATE blocks SET deleted_at=NULL, updated_at=? WHERE id=?",
            [(ts, i) for i in block_ids],
        )
        conn.commit()
        return len(block_ids)
    finally:
        conn.close()


def purge_blocks(block_ids: list[int]) -> int:
    """彻底删除（从回收站永久移除记录，并清理孤立 assets/file_state，磁盘文件仍保留）。"""
    if not block_ids:
        return 0
    conn = connect()
    try:
        conn.executemany("DELETE FROM blocks WHERE id=?", [(i,) for i in block_ids])
        orphans = [
            r[0] for r in conn.execute(
                "SELECT id FROM assets WHERE id NOT IN (SELECT DISTINCT asset_id FROM blocks)"
            ).fetchall()
        ]
        if orphans:
            marks = ",".join(["?"] * len(orphans))
            conn.execute(f"DELETE FROM file_state WHERE asset_id IN ({marks})", orphans)
            conn.execute(f"DELETE FROM assets WHERE id IN ({marks})", orphans)
        conn.commit()
        return len(block_ids)
    finally:
        conn.close()


def find_blocks_by_asset(asset_id: int) -> list[sqlite3.Row]:
    """查询某资产关联的所有 blocks（含软删除）。"""
    conn = connect()
    try:
        return conn.execute(
            "SELECT id, display_name, source_dwg, deleted_at FROM blocks WHERE asset_id=?",
            (asset_id,),
        ).fetchall()
    finally:
        conn.close()


def restore_asset_blocks(asset_id: int, display_name: str = "", source_dwg: str = "") -> int:
    """恢复某资产下处于回收站的图块，并在原字段为空或占位名时补全元数据。"""
    ts = now()
    display_name = (display_name or "").strip()
    source_dwg = (source_dwg or "").strip()
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT id, display_name, source_dwg FROM blocks WHERE asset_id=? AND deleted_at IS NOT NULL",
            (asset_id,),
        ).fetchall()
        for r in rows:
            cur_name = (r["display_name"] or "").strip()
            new_name = r["display_name"]
            if display_name and (not cur_name or cur_name.upper().startswith("XZRK")):
                new_name = display_name
            cur_src = (r["source_dwg"] or "").strip()
            new_src = source_dwg if (source_dwg and not cur_src) else r["source_dwg"]
            conn.execute(
                "UPDATE blocks SET deleted_at=NULL, display_name=?, source_dwg=?, updated_at=? WHERE id=?",
                (new_name, new_src, ts, r["id"]),
            )
        conn.commit()
        return len(rows)
    finally:
        conn.close()


def delete_orphan_asset(asset_id: int) -> None:
    """若某资产已无任何 blocks 引用，则清理该孤立资产及 file_state 记录。"""
    conn = connect()
    try:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM blocks WHERE asset_id=?", (asset_id,)
        ).fetchone()[0]
        if cnt == 0:
            conn.execute("DELETE FROM file_state WHERE asset_id=?", (asset_id,))
            conn.execute("DELETE FROM assets WHERE id=?", (asset_id,))
            conn.commit()
    finally:
        conn.close()


def file_already_done(path: Path) -> bool:
    conn = connect()
    try:
        row = conn.execute(
            "SELECT size, mtime FROM file_state WHERE path=?", (str(path),)
        ).fetchone()
        if not row:
            return False
        st = path.stat()
        return row["size"] == st.st_size and abs(row["mtime"] - st.st_mtime) < 1
    finally:
        conn.close()


def mark_file(path: Path, asset_id: int | None) -> None:
    conn = connect()
    try:
        st = path.stat()
        conn.execute(
            """INSERT INTO file_state(path,size,mtime,asset_id,processed_at)
               VALUES(?,?,?,?,?)
               ON CONFLICT(path) DO UPDATE SET
                 size=excluded.size, mtime=excluded.mtime,
                 asset_id=excluded.asset_id, processed_at=excluded.processed_at""",
            (str(path), st.st_size, st.st_mtime, asset_id, now()),
        )
        conn.commit()
    finally:
        conn.close()
