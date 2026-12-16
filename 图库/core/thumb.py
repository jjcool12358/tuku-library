"""DXF 解析与缩略图渲染（ezdxf + PyMuPDF 后端，不需要 matplotlib）。"""
from __future__ import annotations

import io
import time
from pathlib import Path

import ezdxf
from ezdxf import bbox
from ezdxf.addons.drawing import Frontend, RenderContext, layout
from ezdxf.addons.drawing.config import BackgroundPolicy, ColorPolicy, Configuration
from ezdxf.addons.drawing.pymupdf import PyMuPdfBackend

UNITS = {
    0: "无单位", 1: "英寸", 2: "英尺", 3: "英里", 4: "毫米", 5: "厘米",
    6: "米", 7: "公里", 8: "微英寸", 9: "密尔", 10: "码", 11: "埃",
    12: "纳米", 13: "微米", 14: "分米", 15: "十米", 16: "百米",
}

DARK_BG = "#1e1e1e"


def read_dxf(path: Path):
    """先常规读，失败再走 recover（真实图纸常有小毛病）。"""
    try:
        return ezdxf.readfile(str(path))
    except Exception:
        from ezdxf import recover

        doc, _auditor = recover.readfile(str(path))
        return doc


def inspect_dxf(path: Path, fallback_name: str = "", doc=None) -> dict:
    """抽出图块级信息：块名、单位、图层、实体数、包围盒、是否动态块。

    fallback_name：模型空间里没有 INSERT 时用的占位块名。
    必须由调用方传原始文件名，不能拿 path.stem——转换出来的临时文件是按哈希命名的。
    """
    t0 = time.perf_counter()
    if doc is None:
        doc = read_dxf(path)
    msp = doc.modelspace()
    unit_code = doc.header.get("$INSUNITS", 0)
    box = bbox.extents(msp, fast=True)

    inserts = [e for e in msp if e.dxftype() == "INSERT"]
    blocks: list[dict] = []

    if inserts:
        seen: dict[str, dict] = {}
        for ins in inserts:
            name = ins.dxf.name
            if name in seen:
                seen[name]["count"] += 1
                continue
            try:
                bdef = doc.blocks.get(name)
                n = len(bdef)
                dyn = any(e.dxftype().startswith("BLOCKVISIBILITY") for e in bdef)
            except Exception:
                n, dyn = 0, False
            seen[name] = {
                "block_name": name,
                "layer": ins.dxf.layer,
                "entity_count": n,
                "is_dynamic": 1 if dyn else 0,
                "count": 1,
            }
        blocks = list(seen.values())
    else:
        # 不是块引用，就是一堆图元：当成一个整体图块处理
        blocks = [{
            "block_name": fallback_name or path.stem,
            "layer": "0",
            "entity_count": len(msp),
            "is_dynamic": 0,
            "count": 1,
        }]

    size = box.size if box.has_data else None
    return {
        "dxfversion": doc.dxfversion,
        "unit": UNITS.get(unit_code, str(unit_code)),
        "unit_code": unit_code,
        "bbox_w": round(size.x, 1) if size else None,
        "bbox_h": round(size.y, 1) if size else None,
        "entities": len(msp),
        "blocks": blocks,
        "read_ms": round((time.perf_counter() - t0) * 1000),
    }


def _render_dxf_bytes(doc, px: int, color: bool = True) -> bytes:
    msp = doc.modelspace()
    box = bbox.extents(msp, fast=True)
    if not box.has_data:
        raise RuntimeError("模型空间为空，无法生成缩略图")

    w = max(box.size.x, 1e-6)
    h = max(box.size.y, 1e-6)
    if w >= h:
        pw, ph = 200.0, 200.0 * h / w
    else:
        pw, ph = 200.0 * w / h, 200.0

    cfg = Configuration(
        background_policy=BackgroundPolicy.CUSTOM,
        custom_bg_color=DARK_BG,
        color_policy=ColorPolicy.COLOR if color else ColorPolicy.BLACK,
    )
    page = layout.Page(pw, ph, units=layout.Units.mm, margins=layout.Margins.all(4))
    backend = PyMuPdfBackend()
    Frontend(RenderContext(doc), backend, config=cfg).draw_layout(msp)
    return backend.get_pixmap_bytes(
        page, fmt="png", dpi=max(48, round(px / (200.0 / 25.4))),
        settings=layout.Settings(fit_page=True),
    )


def render_dxf_thumbs(
    dxf_path: Path,
    small_path: Path,
    big_path: Path,
    small_px: int = 512,
    big_px: int = 1024,
    color: bool = True,
    doc=None,
) -> dict:
    """深色 CAD 背景渲染：仅渲染一次高清大图，再下采样出网格小图。"""
    from PIL import Image

    t0 = time.perf_counter()
    if doc is None:
        doc = read_dxf(dxf_path)
    png = _render_dxf_bytes(doc, big_px, color=color)

    big_path.parent.mkdir(parents=True, exist_ok=True)
    big_path.write_bytes(png)

    with Image.open(io.BytesIO(png)) as im:
        small_im = im.copy()
        small_im.thumbnail((small_px, small_px), Image.Resampling.LANCZOS)
        small_path.parent.mkdir(parents=True, exist_ok=True)
        small_im.save(small_path, format="PNG", optimize=True)
        px_str = f"{im.width}x{im.height}"

    return {"px": px_str, "draw_ms": round((time.perf_counter() - t0) * 1000)}


def render_png(dxf_path: Path, png_path: Path, px: int = 512,
               color: bool = True, doc=None) -> dict:
    """渲染模型空间为 PNG（深色 CAD 背景、保留原线色）。"""
    from PIL import Image

    t0 = time.perf_counter()
    if doc is None:
        doc = read_dxf(dxf_path)
    png = _render_dxf_bytes(doc, px, color=color)

    png_path.parent.mkdir(parents=True, exist_ok=True)
    png_path.write_bytes(png)

    with Image.open(io.BytesIO(png)) as im:
        px_str = f"{im.width}x{im.height}"
    return {"px": px_str, "draw_ms": round((time.perf_counter() - t0) * 1000)}


def render_image_thumbs(
    img_path: Path,
    small_path: Path,
    big_path: Path,
    small_px: int = 512,
    big_px: int = 1024,
) -> dict:
    """为普通图片生成双尺寸 PNG 缩略图（自动校正 EXIF 方向）。"""
    from PIL import Image, ImageOps

    t0 = time.perf_counter()
    with Image.open(img_path) as raw:
        im = ImageOps.exif_transpose(raw)
        orig_w, orig_h = im.size
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA" if "A" in im.getbands() else "RGB")

        big_im = im.copy()
        big_im.thumbnail((big_px, big_px), Image.Resampling.LANCZOS)
        big_path.parent.mkdir(parents=True, exist_ok=True)
        big_im.save(big_path, format="PNG", optimize=True)

        small_im = big_im.copy()
        small_im.thumbnail((small_px, small_px), Image.Resampling.LANCZOS)
        small_path.parent.mkdir(parents=True, exist_ok=True)
        small_im.save(small_path, format="PNG", optimize=True)

    return {
        "px": f"{orig_w}x{orig_h}",
        "width": orig_w,
        "height": orig_h,
        "draw_ms": round((time.perf_counter() - t0) * 1000),
    }
