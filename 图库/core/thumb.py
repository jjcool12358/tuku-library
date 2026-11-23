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


def read_dxf(path: Path):
    """先常规读，失败再走 recover（真实图纸常有小毛病）。"""
    try:
        return ezdxf.readfile(str(path))
    except Exception:
        from ezdxf import recover

        doc, _auditor = recover.readfile(str(path))
        return doc


def inspect_dxf(path: Path, fallback_name: str = "") -> dict:
    """抽出图块级信息：块名、单位、图层、实体数、包围盒、是否动态块。

    fallback_name：模型空间里没有 INSERT 时用的占位块名。
    必须由调用方传原始文件名，不能拿 path.stem——转换出来的临时文件是按哈希命名的。
    """
    t0 = time.perf_counter()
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


def render_png(dxf_path: Path, png_path: Path, px: int = 512,
               color: bool = True) -> dict:
    """渲染模型空间为 PNG。白色背景、保留 CAD 里的原线色（与图纸一致）。"""
    t0 = time.perf_counter()
    doc = read_dxf(dxf_path)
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
        background_policy=BackgroundPolicy.WHITE,
        color_policy=ColorPolicy.COLOR if color else ColorPolicy.BLACK,
    )
    page = layout.Page(pw, ph, units=layout.Units.mm, margins=layout.Margins.all(4))
    backend = PyMuPdfBackend()
    Frontend(RenderContext(doc), backend, config=cfg).draw_layout(msp)
    png = backend.get_pixmap_bytes(
        page, fmt="png", dpi=max(48, round(px / (200.0 / 25.4))),
        settings=layout.Settings(fit_page=True),
    )

    png_path.parent.mkdir(parents=True, exist_ok=True)
    png_path.write_bytes(png)

    from PIL import Image

    im = Image.open(io.BytesIO(png)).convert("L")
    ink = sum(im.histogram()[:200]) / (im.width * im.height)
    return {"px": f"{im.width}x{im.height}", "ink": round(ink * 100, 2),
            "draw_ms": round((time.perf_counter() - t0) * 1000)}
