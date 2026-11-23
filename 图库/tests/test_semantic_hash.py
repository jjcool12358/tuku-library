from __future__ import annotations

import tempfile
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest import mock

import ezdxf

from core import config, db, ingest
from core.semantic_hash import dxf_semantic_hash


TEST_TMP_ROOT = Path(__file__).resolve().parent / ".tmp"


def make_dxf(
    path: Path,
    *,
    reverse: bool = False,
    line_end: float = 100.0,
    coordinate_offset: float = 0.0,
    insunits: int = 4,
    insbase: tuple[float, float, float] = (0.0, 0.0, 0.0),
    block_radius: float = 5.0,
    stamp: float = 2461041.5,
    guid_tag: str = "A0000001",
) -> None:
    doc = ezdxf.new("R2010", setup=True)
    doc.header["$INSUNITS"] = insunits
    doc.header["$INSBASE"] = insbase
    doc.header["$TDUPDATE"] = stamp
    doc.header["$FINGERPRINTGUID"] = (
        f"{{{guid_tag}-1111-2222-3333-444444444444}}"
    )
    doc.header["$VERSIONGUID"] = "{AAAAAAAA-1111-2222-3333-BBBBBBBBBBBB}"

    block = doc.blocks.new("DETAIL")
    block.add_circle((0, 0), block_radius, dxfattribs={"layer": "0"})
    block.add_text("节点大样", dxfattribs={"height": 2.5})

    msp = doc.modelspace()
    draw_line = lambda: msp.add_line(
        (coordinate_offset, coordinate_offset),
        (line_end + coordinate_offset, coordinate_offset),
    )
    draw_circle = lambda: msp.add_circle(
        (20 + coordinate_offset, 20 + coordinate_offset), 4
    )
    draw_insert = lambda: msp.add_blockref(
        "DETAIL", (40 + coordinate_offset, coordinate_offset)
    )
    operations = [draw_line, draw_circle, draw_insert]
    if reverse:
        operations.reverse()
    for operation in operations:
        operation()
    doc.saveas(path)


class SemanticHashTests(unittest.TestCase):
    def setUp(self) -> None:
        TEST_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=TEST_TMP_ROOT)
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_export_metadata_and_entity_order_are_ignored(self) -> None:
        left = self.tmp / "left.dxf"
        right = self.tmp / "right.dxf"
        make_dxf(left)
        make_dxf(
            right,
            reverse=True,
            stamp=2461363.75,
            guid_tag="B0000002",
        )
        self.assertNotEqual(left.read_bytes(), right.read_bytes())
        self.assertEqual(dxf_semantic_hash(left), dxf_semantic_hash(right))

    def test_geometry_and_block_content_changes_are_detected(self) -> None:
        base = self.tmp / "base.dxf"
        geometry = self.tmp / "geometry.dxf"
        block = self.tmp / "block.dxf"
        make_dxf(base)
        make_dxf(geometry, line_end=101.0)
        make_dxf(block, block_radius=5.5)
        base_hash = dxf_semantic_hash(base)
        self.assertNotEqual(base_hash, dxf_semantic_hash(geometry))
        self.assertNotEqual(base_hash, dxf_semantic_hash(block))

    def test_export_localisation_roundtrip_noise_is_ignored(self) -> None:
        base = self.tmp / "base.dxf"
        noisy = self.tmp / "noisy.dxf"
        make_dxf(base)
        # This is the residual seen after translating and localising a WCS
        # detail near (100000, 250000).  It is several orders of magnitude
        # below drawing precision, but distinct from exact zero.
        make_dxf(noisy, coordinate_offset=-5.8e-11)
        self.assertEqual(dxf_semantic_hash(base), dxf_semantic_hash(noisy))

        visible_change = self.tmp / "visible-change.dxf"
        make_dxf(visible_change, coordinate_offset=1e-6)
        self.assertNotEqual(
            dxf_semantic_hash(base), dxf_semantic_hash(visible_change)
        )

    def test_units_and_insertion_base_are_parts_of_identity(self) -> None:
        base = self.tmp / "base.dxf"
        units = self.tmp / "units.dxf"
        origin = self.tmp / "origin.dxf"
        make_dxf(base)
        make_dxf(units, insunits=6)
        make_dxf(origin, insbase=(1000.0, 2000.0, 0.0))
        base_hash = dxf_semantic_hash(base)
        self.assertNotEqual(base_hash, dxf_semantic_hash(units))
        self.assertNotEqual(base_hash, dxf_semantic_hash(origin))


class IngestDedupTests(unittest.TestCase):
    def test_same_cad_content_is_ingested_once(self) -> None:
        TEST_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=TEST_TMP_ROOT) as td:
            root = Path(td)
            data = root / "data"
            source_dir = root / "sources"
            source_dir.mkdir()
            first = source_dir / "first.dxf"
            second = source_dir / "second.dxf"
            make_dxf(first)
            make_dxf(
                second,
                reverse=True,
                stamp=2461363.75,
                guid_tag="B0000002",
            )

            with ExitStack() as stack:
                stack.enter_context(mock.patch.multiple(
                    config,
                    DATA=data,
                    FILES=data / "files",
                    THUMBS=data / "thumbs",
                    TMP=data / "tmp",
                    DB_PATH=data / "library.db",
                ))
                config.ensure_dirs()
                db.init()
                result1 = ingest.ingest_file(first)
                result2 = ingest.ingest_file(second)

                with closing(db.connect()) as conn:
                    assets = conn.execute("SELECT * FROM assets").fetchall()
                    blocks = conn.execute("SELECT * FROM blocks").fetchall()

            self.assertEqual(result1["status"], "ok")
            self.assertEqual(result2["status"], "duplicate")
            self.assertEqual(result1["asset_id"], result2["asset_id"])
            self.assertEqual(len(assets), 1)
            self.assertEqual(
                assets[0]["content_hash"], ingest.sha256_of(first)
            )
            self.assertNotEqual(
                ingest.sha256_of(first), ingest.sha256_of(second)
            )
            self.assertIsNotNone(assets[0]["semantic_hash"])
            self.assertGreaterEqual(len(blocks), 1)


if __name__ == "__main__":
    unittest.main()
