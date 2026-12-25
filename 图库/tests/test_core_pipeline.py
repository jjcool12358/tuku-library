from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest import mock

import ezdxf
from PIL import Image

import app as server
from core import config, db, ingest


TEST_TMP_ROOT = Path(__file__).resolve().parent / ".tmp"


def make_simple_dxf(path: Path, *, width: float = 100.0, height: float = 50.0) -> None:
    doc = ezdxf.new("R2010", setup=True)
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_line((0, 0), (width, 0), dxfattribs={"color": 2})  # yellow
    msp.add_line((0, 0), (0, height), dxfattribs={"color": 4})  # cyan
    doc.saveas(path)


class CorePipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        TEST_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=TEST_TMP_ROOT)
        self.root = Path(self._tmp.name)
        self.data = self.root / "data"
        self.inbox = self.root / "inbox"
        self.inbox.mkdir(parents=True, exist_ok=True)

        self._stack = ExitStack()
        self._stack.enter_context(mock.patch.multiple(
            config,
            DATA=self.data,
            FILES=self.data / "files",
            THUMBS=self.data / "thumbs",
            TMP=self.data / "tmp",
            DB_PATH=self.data / "library.db",
            CONFIG_PATH=self.data / "config.json",
            DEFAULT_INBOX=self.inbox,
        ))
        config.ensure_dirs()
        db.init()

    def tearDown(self) -> None:
        self._stack.close()
        self._tmp.cleanup()

    def test_companion_json_auto_naming_and_placeholder_skip(self) -> None:
        dxf1 = self.inbox / "beam_detail.dxf"
        make_simple_dxf(dxf1, width=200, height=80)
        dxf1.with_suffix(".json").write_text(json.dumps({
            "detail_name": "框架梁吊筋大样",
            "source_dwg": "主楼结构平面图.dwg",
        }, ensure_ascii=False), encoding="utf-8")

        dxf2 = self.inbox / "XZRK20261127120000.dxf"
        make_simple_dxf(dxf2, width=300, height=120)
        dxf2.with_suffix(".json").write_text(json.dumps({
            "detail_name": "XZRK20261127120000",
            "source_dwg": "地下室顶板.dwg",
        }, ensure_ascii=False), encoding="utf-8")

        r1 = ingest.ingest_file(dxf1)
        r2 = ingest.ingest_file(dxf2)
        self.assertEqual(r1["status"], "ok")
        self.assertEqual(r2["status"], "ok")

        rows = db.list_blocks()
        by_source = {r["source_dwg"]: r for r in rows}
        self.assertEqual(by_source["主楼结构平面图.dwg"]["display_name"], "框架梁吊筋大样")
        self.assertEqual(by_source["地下室顶板.dwg"]["display_name"], "")

        # Search by source_dwg
        found = db.list_blocks(q="主楼结构平面图")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["display_name"], "框架梁吊筋大样")

    def test_dark_cad_thumbnails_and_sorting_and_note(self) -> None:
        dxf_a = self.inbox / "a.dxf"
        dxf_b = self.inbox / "b.dxf"
        make_simple_dxf(dxf_a, width=100, height=50)
        make_simple_dxf(dxf_b, width=400, height=200)
        dxf_a.with_suffix(".json").write_text(json.dumps({"detail_name": "B大样"}), encoding="utf-8")
        dxf_b.with_suffix(".json").write_text(json.dumps({"detail_name": "A大样"}), encoding="utf-8")

        ingest.ingest_file(dxf_a)
        ingest.ingest_file(dxf_b)

        rows_name = db.list_blocks(sort="name")
        self.assertEqual([r["display_name"] for r in rows_name], ["A大样", "B大样"])

        rows_size = db.list_blocks(sort="size")
        self.assertEqual([r["display_name"] for r in rows_size], ["A大样", "B大样"])

        # Check dark background (#1e1e1e = RGB(30, 30, 30)) & dual sizes
        first = rows_name[0]
        small_path = self.data / first["thumb_rel"]
        big_path = self.data / first["thumb_rel"].replace(".png", "_big.png")
        self.assertTrue(small_path.exists())
        self.assertTrue(big_path.exists())
        with Image.open(small_path) as im_s:
            self.assertLessEqual(max(im_s.size), 512)
            px = im_s.convert("RGB").getpixel((2, 2))
            self.assertEqual(px, (30, 30, 30))
        with Image.open(big_path) as im_b:
            self.assertGreater(max(im_b.size), 512)

        # Note persistence & search
        db.set_note(first["id"], "22G101-1 节点")
        noted = db.list_blocks(q="22G101-1")
        self.assertEqual(len(noted), 1)
        self.assertEqual(noted[0]["note"], "22G101-1 节点")

    def test_recycle_auto_restore_and_purge_reingest(self) -> None:
        dxf = self.inbox / "col_detail.dxf"
        make_simple_dxf(dxf, width=150, height=150)

        r1 = ingest.ingest_file(dxf)
        self.assertEqual(r1["status"], "ok")
        bid = db.list_blocks()[0]["id"]
        db.set_category(bid, 2)

        # Soft-delete should exclude from category count
        db.delete_blocks([bid])
        cats = {c["id"]: c["n"] for c in db.list_categories()}
        self.assertEqual(cats[2], 0)

        # Re-ingest while in recycle bin -> auto-restore & backfill metadata
        dxf.with_suffix(".json").write_text(json.dumps({
            "detail_name": "柱加密区大样",
            "source_dwg": "柱表.dwg",
        }, ensure_ascii=False), encoding="utf-8")
        r2 = ingest.ingest_file(dxf)
        self.assertEqual(r2["status"], "restored")
        restored = db.get_block(bid)
        self.assertIsNotNone(restored)
        self.assertEqual(restored["display_name"], "柱加密区大样")
        self.assertEqual(restored["source_dwg"], "柱表.dwg")

        # Soft-delete + purge -> orphan asset cleaned, re-ingest succeeds as ok
        db.delete_blocks([bid])
        db.purge_blocks([bid])
        with closing(db.connect()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM file_state").fetchone()[0], 0)

        r3 = ingest.ingest_file(dxf)
        self.assertEqual(r3["status"], "ok")
        self.assertEqual(len(db.list_blocks()), 1)

    def test_image_ingest_and_regenerate_previews(self) -> None:
        img_path = self.inbox / "detail_photo.png"
        Image.new("RGB", (1400, 700), color=(40, 120, 200)).save(img_path)

        r = ingest.ingest_file(img_path)
        self.assertEqual(r["status"], "ok")
        row = db.list_blocks()[0]
        self.assertEqual(row["unit"], "px")
        self.assertEqual(row["bbox_w"], 1400)
        self.assertEqual(row["bbox_h"], 700)

        with closing(db.connect()) as conn:
            asset = conn.execute("SELECT kind FROM assets WHERE id=?", (r["asset_id"],)).fetchone()
            self.assertEqual(asset["kind"], "image")

        small_path = self.data / row["thumb_rel"]
        big_path = self.data / row["thumb_rel"].replace(".png", "_big.png")
        small_path.unlink()
        big_path.unlink()

        reg = ingest.regenerate_previews(exe=None)
        self.assertEqual(reg["ok"], 1)
        self.assertEqual(reg["error"], 0)
        self.assertTrue(small_path.exists())
        self.assertTrue(big_path.exists())

    def test_flask_api_smoke(self) -> None:
        dxf = self.inbox / "wall.dxf"
        make_simple_dxf(dxf, width=120, height=60)
        dxf.with_suffix(".json").write_text(json.dumps({"detail_name": "剪力墙暗柱"}), encoding="utf-8")
        ingest.ingest_file(dxf)
        bid = db.list_blocks()[0]["id"]

        client = server.app.test_client()
        resp = client.patch(f"/api/items/{bid}", json={"note": "03G101"})
        self.assertEqual(resp.status_code, 200)

        items_resp = client.get("/api/items?sort=name&q=03G101")
        self.assertEqual(items_resp.status_code, 200)
        data = items_resp.get_json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["note"], "03G101")


    def test_api_cad_ingest_endpoint(self) -> None:
        client = server.app.test_client()
        with (
            mock.patch.object(server.config, "save_inbox_shared") as mock_save,
            mock.patch.object(
                server.cad,
                "start_xzrk_in_cad",
                return_value={"ok": True, "doc": "Drawing1.dwg"},
            ) as mock_start,
        ):
            resp = client.post("/api/cad-ingest")
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.get_json()["ok"])
            self.assertEqual(resp.get_json()["doc"], "Drawing1.dwg")
            mock_save.assert_called_once()
            mock_start.assert_called_once()

        with (
            mock.patch.object(server.config, "save_inbox_shared"),
            mock.patch.object(
                server.cad,
                "start_xzrk_in_cad",
                return_value={"ok": False, "error": "未检测到 CAD"},
            ),
        ):
            resp = client.post("/api/cad-ingest")
            self.assertEqual(resp.status_code, 409)
            self.assertFalse(resp.get_json()["ok"])
            self.assertEqual(resp.get_json()["error"], "未检测到 CAD")

    def test_batch_order_preserved_in_newest_sort(self) -> None:
        # 故意按 3, 1, 2 顺序入库（同一批次 batch_time=1000）
        for idx, w in ((3, 103), (1, 101), (2, 102)):
            p = self.inbox / f"batch1_{idx}.dxf"
            make_simple_dxf(p, width=w, height=50)
            p.with_suffix(".json").write_text(json.dumps({
                "detail_name": f"第一批-{idx}",
                "batch_index": idx,
                "batch_time": 1000,
            }, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(ingest.ingest_file(p)["status"], "ok")

        # 较新的第二批（batch_time=2000）应排在第一批之前，且批内仍按 1, 2 升序
        for idx, w in ((2, 202), (1, 201)):
            p = self.inbox / f"batch2_{idx}.dxf"
            make_simple_dxf(p, width=w, height=60)
            p.with_suffix(".json").write_text(json.dumps({
                "detail_name": f"第二批-{idx}",
                "batch_index": idx,
                "batch_time": 2000,
            }, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(ingest.ingest_file(p)["status"], "ok")

        rows = db.list_blocks(sort="newest")
        self.assertEqual(
            [r["display_name"] for r in rows],
            ["第二批-1", "第二批-2", "第一批-1", "第一批-2", "第一批-3"],
        )

    def test_unblock_zone_identifier_on_dll(self) -> None:
        import os

        if os.name != "nt":
            self.skipTest("Zone.Identifier is Windows-only")
        from core import cad

        dll = self.root / "fake_plugin.dll"
        dll.write_bytes(b"MZ_FAKE_DLL")
        with open(f"{dll}:Zone.Identifier", "w", encoding="utf-8") as ads:
            ads.write("[ZoneTransfer]\r\nZoneId=3\r\n")
        self.assertTrue(cad._has_zone_identifier(dll))
        resolved = cad._prepare_loadable_dll(dll)
        self.assertFalse(cad._has_zone_identifier(resolved))
        self.assertFalse(cad._has_zone_identifier(dll))
        self.assertEqual(resolved.read_bytes(), b"MZ_FAKE_DLL")
        self.assertIn("tuku", str(resolved))


if __name__ == "__main__":
    unittest.main()
