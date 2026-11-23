"""入库流水线：文件 -> 去重 -> 复制 -> DWG转DXF -> 抽块 -> 缩略图 -> 写库。"""
from __future__ import annotations

import hashlib
import shutil
import time
from pathlib import Path

from . import cad, config, db, thumb
from .semantic_hash import SemanticHashError, dxf_semantic_hash


def sha256_of(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _find_existing(h: str, semantic_hash: str | None = None):
    """Find an existing asset.

    DXF uses CAD semantic equality; other formats keep physical SHA-256
    equality.  Existing DXF rows are backfilled lazily on the first lookup so
    libraries created before semantic hashes were introduced keep working.
    """
    conn = db.connect()
    try:
        if semantic_hash:
            row = conn.execute(
                "SELECT id, rel_path FROM assets WHERE semantic_hash=?",
                (semantic_hash,),
            ).fetchone()
            if row:
                return row

            # A file whose bytes differ can still be an exact CAD duplicate.
            # Normalize legacy DXF assets once; every successfully processed
            # row is persisted so later imports remain an indexed lookup.
            legacy = conn.execute(
                """SELECT id, rel_path FROM assets
                   WHERE ext='.dxf' AND semantic_hash IS NULL AND rel_path IS NOT NULL"""
            ).fetchall()
            for old in legacy:
                stored = config.DATA / old["rel_path"]
                if not stored.exists():
                    continue
                try:
                    old_semantic = dxf_semantic_hash(stored)
                except Exception:
                    continue
                conn.execute(
                    "UPDATE assets SET semantic_hash=? WHERE id=?",
                    (old_semantic, old["id"]),
                )
                if old_semantic == semantic_hash:
                    conn.commit()
                    return old
            conn.commit()
            return None

        return conn.execute(
            "SELECT id, rel_path FROM assets WHERE content_hash=?", (h,)
        ).fetchone()
    finally:
        conn.close()


def ingest_file(path: Path, exe: Path | None = None, force: bool = False) -> dict:
    """返回 {status: ok|duplicate|error, ...}。整个过程不抛异常，错误写进结果。"""
    t0 = time.perf_counter()
    path = Path(path)
    ext = path.suffix.lower()

    if ext not in config.SUPPORTED_EXT:
        return {"status": "skip", "file": path.name, "reason": f"不支持 {ext}"}

    try:
        h = sha256_of(path)
    except OSError as e:
        return {"status": "error", "file": path.name, "reason": str(e)}

    semantic_hash: str | None = None
    input_note = ""
    if ext == ".dxf":
        try:
            semantic_hash = dxf_semantic_hash(path)
        except SemanticHashError as e:
            # A malformed DXF must not stop ingestion.  Fall back to physical
            # equality and leave semantic_hash empty for a later recovery.
            input_note = f"DXF 语义判重不可用，已回退文件哈希：{e}"

    if not force:
        old = _find_existing(h, semantic_hash)
        if old:
            db.mark_file(path, old["id"])
            result = {"status": "duplicate", "file": path.name, "asset_id": old["id"]}
            if input_note:
                result["note"] = input_note
            return result

    rel = f"files/{h[:2]}/{h}{ext}"
    dst = config.DATA / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not dst.exists() or force:
        try:
            shutil.copy2(path, dst)
        except OSError as e:
            return {"status": "error", "file": path.name, "reason": f"复制失败 {e}"}

    # 统一准备一个 DXF 供解析/渲染
    dxf_path: Path | None = None
    conv_note = ""
    if ext == ".dxf":
        dxf_path = dst
    elif ext == ".dwg":
        if exe is None:
            return _save_asset_error(
                path, h, rel, dst, "未找到 accoreconsole.exe", semantic_hash
            )
        out = config.TMP / f"{h}.dxf"
        ok, note = cad.dwg_to_dxf(exe, dst, out)
        if not ok:
            return _save_asset_error(path, h, rel, dst, note, semantic_hash)
        dxf_path = out
        conv_note = note

    info = None
    thumb_rel = None
    tinfo = {"draw_ms": 0, "px": ""}
    if dxf_path is not None:
        try:
            info = thumb.inspect_dxf(dxf_path, fallback_name=path.stem)
            png_rel = f"thumbs/{h[:2]}/{h}.png"
            big_rel = f"thumbs/{h[:2]}/{h}_big.png"
            tinfo = thumb.render_png(dxf_path, config.DATA / png_rel, config.THUMB_PX)
            thumb.render_png(dxf_path, config.DATA / big_rel, config.THUMB_BIG_PX)
            thumb_rel = png_rel
        except Exception as e:  # noqa: BLE001
            # 缩略图失败不算入库失败：块信息仍可保留
            conv_note = f"缩略图失败: {type(e).__name__}: {e}"

    asset_id, block_ids = _save_asset(
        path, h, rel, dxf_path, info, thumb_rel, semantic_hash
    )

    if dxf_path is not None and dxf_path != dst and str(dxf_path).startswith(str(config.TMP)):
        try:
            dxf_path.unlink(missing_ok=True)
        except OSError:
            pass

    db.mark_file(path, asset_id)
    return {
        "status": "ok",
        "file": path.name,
        "asset_id": asset_id,
        "blocks": len(block_ids),
        "names": [],
        "note": "; ".join(x for x in (input_note, conv_note) if x),
        "ms": round((time.perf_counter() - t0) * 1000),
        "thumb_ms": tinfo.get("draw_ms"),
    }


def _save_asset_error(
    path: Path, h: str, rel: str, dst: Path, msg: str,
    semantic_hash: str | None = None,
) -> dict:
    ts = db.now()
    conn = db.connect()
    try:
        cur = conn.execute(
            """INSERT INTO assets(storage_mode,abs_path,rel_path,display_name,ext,
                                  byte_size,mtime,content_hash,semantic_hash,kind,
                                  status,error,created_at,updated_at)
               VALUES('managed',?,?,?,?,?,?,?,?, 'cad', 'error', ?,?,?)""",
            (str(path), rel, path.stem, path.suffix.lower(), dst.stat().st_size,
             int(dst.stat().st_mtime), h, semantic_hash, msg, ts, ts),
        )
        conn.commit()
        asset_id = cur.lastrowid
    finally:
        conn.close()
    return {"status": "error", "file": path.name, "asset_id": asset_id, "reason": msg}


def _save_asset(path: Path, h: str, rel: str, dxf_path: Path | None,
                info: dict | None, thumb_rel: str | None,
                semantic_hash: str | None = None) -> tuple[int, list[int]]:
    ts = db.now()
    st = (config.DATA / rel).stat()
    conn = db.connect()
    try:
        cur = conn.execute(
            """INSERT INTO assets(storage_mode,abs_path,rel_path,display_name,ext,
                                  byte_size,mtime,content_hash,semantic_hash,kind,
                                  status,created_at,updated_at)
               VALUES('managed',?,?,?,?,?,?,?,?, 'cad', 'ok', ?,?)""",
            (str(path), rel, path.stem, path.suffix.lower(), st.st_size,
             int(st.st_mtime), h, semantic_hash, ts, ts),
        )
        asset_id = cur.lastrowid

        block_ids: list[int] = []
        if info:
            # 单位相同才有意义；空图也要留一条记录，否则库里看不到这个文件
            items = info["blocks"] or [{
                "block_name": path.stem, "layer": "0",
                "entity_count": 0, "is_dynamic": 0,
            }]
            for b in items:
                # display_name 留空 = 未命名，界面显示「未命名 · 11-03 10:20」，
                # 由用户在图库里统一命名。直接拿块名当初值不行：WBLOCK 出来的块名
                # 往往是 "20230828.16485500" 这种时间戳，甚至是一串哈希。
                cur2 = conn.execute(
                    """INSERT INTO blocks(asset_id,block_name,display_name,unit,layer,
                                          is_dynamic,entity_count,bbox_w,bbox_h,
                                          thumb_rel,source,created_at,updated_at)
                       VALUES(?,?, '',?,?,?,?,?,?,?, 'xzrk', ?,?)""",
                    (asset_id, b["block_name"], info["unit"],
                     b.get("layer", "0"), b.get("is_dynamic", 0),
                     b.get("entity_count"), info["bbox_w"], info["bbox_h"],
                     thumb_rel, ts, ts),
                )
                block_ids.append(cur2.lastrowid)
        else:
            cur2 = conn.execute(
                """INSERT INTO blocks(asset_id,block_name,display_name,layer,
                                      thumb_rel,source,created_at,updated_at)
                   VALUES(?,?, '', '0', ?, 'xzrk', ?,?)""",
                (asset_id, path.stem, thumb_rel, ts, ts),
            )
            block_ids.append(cur2.lastrowid)
        conn.commit()
        return asset_id, block_ids
    finally:
        conn.close()


def regenerate_previews(exe: Path | None, on_item=None) -> dict:
    """重新渲染所有已入库块的高清+网格缩略图（DWG 需 accoreconsole 转 DXF）。"""
    conn = db.connect()
    try:
        rows = conn.execute(
            """SELECT DISTINCT rel_path, content_hash FROM assets
                WHERE status='ok'"""
        ).fetchall()
    finally:
        conn.close()
    result = {"ok": 0, "skip": 0, "error": 0}
    for r in rows:
        rel = r["rel_path"] or ""
        ext = ("." + rel.rsplit(".", 1)[-1].lower()) if "." in rel else ""
        src = config.DATA / rel
        if ext not in config.SUPPORTED_EXT or not src.exists():
            result["skip"] += 1
            continue
        if ext == ".dxf":
            dxf_path = src
        else:
            if exe is None:
                result["skip"] += 1
                continue
            out = config.TMP / f"{r['content_hash']}_reg.dxf"
            ok, _ = cad.dwg_to_dxf(exe, src, out)
            if not ok:
                result["error"] += 1
                continue
            dxf_path = out
        try:
            h = r["content_hash"]
            thumb.render_png(dxf_path, config.DATA / f"thumbs/{h[:2]}/{h}.png", config.THUMB_PX)
            thumb.render_png(dxf_path, config.DATA / f"thumbs/{h[:2]}/{h}_big.png", config.THUMB_BIG_PX)
            result["ok"] += 1
        except Exception:
            result["error"] += 1
        finally:
            if dxf_path != src and str(dxf_path).startswith(str(config.TMP)):
                try:
                    dxf_path.unlink(missing_ok=True)
                except OSError:
                    pass
        if on_item:
            on_item(rel)
    return result


def scan(inbox: Path, exe: Path | None, on_item=None, force: bool = False) -> dict:
    """扫一遍目录（不递归子目录以外太深，图库的 inbox 是平的）。"""
    result = {"ok": 0, "duplicate": 0, "error": 0, "skip": 0, "items": []}
    if not inbox.exists():
        return result
    files = sorted(
        (p for p in inbox.iterdir() if p.is_file() and not p.name.startswith("~$")),
        key=lambda p: p.stat().st_mtime,
    )
    for p in files:
        if p.suffix.lower() not in config.SUPPORTED_EXT:
            result["skip"] += 1
            continue
        if not force and db.file_already_done(p):
            result["skip"] += 1
            continue
        r = ingest_file(p, exe=exe, force=force)
        result[r["status"]] = result.get(r["status"], 0) + 1
        result["items"].append(r)
        if on_item:
            on_item(r)
    return result
