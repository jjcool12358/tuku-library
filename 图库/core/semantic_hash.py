"""Stable CAD-content fingerprints for DXF de-duplication.

DXF files exported from the same geometry are not byte-identical: AutoCAD
writes new timestamps, GUIDs and handles on every export.  A file SHA-256 is
therefore useful for storage, but it is the wrong equality test for the image
library.

This module hashes a canonical representation of the DXF content:

* model-space entities, with entity order removed;
* block definitions and the entities inside them;
* layers, linetypes, text and dimension styles;
* drawing units and insertion base.

Object handles, owners, layout pointers, timestamps, GUIDs, preview blobs and
other export-only metadata are deliberately excluded.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, Iterable, Sequence

import ezdxf
from ezdxf.document import Drawing
from ezdxf.lldxf import loader, tagwriter


class SemanticHashError(RuntimeError):
    """The DXF cannot be read or normalized reliably."""


# Header variables which affect how the content is interpreted or displayed.
_HEADER_KEYS = {
    "$INSUNITS",
    "$INSBASE",
    "$MEASUREMENT",
    "$LUNITS",
    "$LUPREC",
    "$AUNITS",
    "$AUPREC",
    "$DIMSTYLE",
    "$DIMASSOC",
    "$LTSCALE",
    "$CELTSCALE",
    "$PSLTSCALE",
    "$PSTYLEMODE",
}

# Layouts and view settings are session/display state, not reusable detail
# geometry.  Symbol tables which affect entity appearance are retained.
_EXCLUDED_TABLES = {"VPORT", "VIEW", "UCS"}

_LAYOUT_BLOCK_RE = re.compile(r"^\*Paper_Space\d*$", re.IGNORECASE)
_SCALAR_DECIMAL_PLACES = 9


def _is_layout_block(name: str) -> bool:
    return name.lower() == "*model_space" or bool(_LAYOUT_BLOCK_RE.match(name))


def _is_anonymous_block(name: str) -> bool:
    return name.startswith("*") or name.upper().startswith("A$C")


def _is_handle_or_pointer_code(code: int) -> bool:
    """DXF group codes whose values are database identities, not semantics."""
    return (
        code in {5, 105, 330, 331, 332, 390, 1005}
        or 310 <= code <= 329       # arbitrary/preview handles and binary blobs
        or 339 <= code <= 369       # hard/soft ownership and object pointers
    )


def _normalise_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return str(value)
        # Export-localized geometry can still retain a few 1e-11 units of
        # cancellation noise after subtracting a large WCS base point.  Nine
        # decimal places are far below construction-drawing precision while
        # remaining stable across those round trips.
        rounded = round(value, _SCALAR_DECIMAL_PLACES)
        return 0.0 if rounded == 0 else rounded
    if isinstance(value, bytes):
        return {"bytes_len": len(value)}
    if isinstance(value, Sequence):
        return [_normalise_scalar(v) for v in value]
    # ezdxf uses Vec3 for point group codes.
    try:
        return [_normalise_scalar(float(v)) for v in value]
    except (TypeError, ValueError):
        return str(value)


def _canonical_tags(
    tags: Iterable[Any],
    *,
    skip_zero: bool = False,
    anonymous_blocks: dict[str, str] | None = None,
) -> list[list[Any]]:
    out: list[list[Any]] = []
    entity_type = ""
    for tag in tags:
        code = int(tag.code)
        value = tag.value
        if code == 0:
            if skip_zero:
                continue
            entity_type = str(value).upper()
        if code in {67, 102, 410, 999} or _is_handle_or_pointer_code(code):
            continue

        # Anonymous blocks (notably dimension geometry blocks such as *D1)
        # may be numbered differently between equivalent exports.
        if code == 2 and anonymous_blocks and entity_type in {
            "INSERT", "DIMENSION", "ARC_DIMENSION", "LARGE_RADIAL_DIMENSION",
        }:
            value = anonymous_blocks.get(str(value), value)
        out.append([code, _normalise_scalar(value)])
    return out


def _json_key(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _read_dxf(path: Path) -> Drawing:
    try:
        return ezdxf.readfile(str(path))
    except Exception as first_error:  # noqa: BLE001
        try:
            from ezdxf import recover

            doc, _auditor = recover.readfile(str(path))
            return doc
        except Exception as recovery_error:  # noqa: BLE001
            raise SemanticHashError(
                f"DXF 读取失败: {type(first_error).__name__}: {first_error}; "
                f"恢复读取失败: {type(recovery_error).__name__}: {recovery_error}"
            ) from recovery_error


def _header_values(section_items: list[Any]) -> list[list[Any]]:
    if not section_items:
        return []
    tags = section_items[0]
    out: list[list[Any]] = []
    current: str | None = None
    values: list[list[Any]] = []
    for tag in tags:
        if int(tag.code) == 9:
            if current in _HEADER_KEYS:
                out.append([current, values])
            current = str(tag.value)
            values = []
        elif current is not None:
            values.append([int(tag.code), _normalise_scalar(tag.value)])
    if current in _HEADER_KEYS:
        out.append([current, values])
    return sorted(out, key=_json_key)


def _table_entries(section_items: list[Any]) -> list[tuple[str, list[Any]]]:
    entries: list[tuple[str, list[Any]]] = []
    table_type = ""
    collecting = False
    current: list[Any] = []

    def flush() -> None:
        nonlocal current
        if collecting and current and table_type not in _EXCLUDED_TABLES:
            entries.append((table_type, _canonical_tags(current, skip_zero=True)))
        current = []

    for item in section_items:
        if not item:
            continue
        first_code = int(item[0].code)
        first_value = str(item[0].value).upper() if first_code == 0 else ""
        if first_code == 0 and first_value == "TABLE":
            flush()
            table_type = next(
                (str(tag.value).upper() for tag in item if int(tag.code) == 2),
                "",
            )
            collecting = False
        elif first_code == 0 and first_value == "ENDTAB":
            flush()
            table_type = ""
            collecting = False
        elif first_code == 0 and first_value == table_type:
            flush()
            collecting = True
            current = list(item)
        elif collecting:
            current.extend(item)
    flush()
    return entries


def _split_blocks(
    section_items: list[Any],
) -> list[tuple[str, list[Any], list[list[Any]]]]:
    """Return (name, BLOCK tags, content tags) for every block definition."""
    blocks: list[tuple[str, list[Any], list[list[Any]]]] = []
    block_tags: list[Any] | None = None
    content: list[list[Any]] = []
    block_name = ""

    for item in section_items:
        if not item:
            continue
        code = int(item[0].code)
        value = str(item[0].value).upper() if code == 0 else ""
        if code == 0 and value == "BLOCK":
            block_tags = list(item)
            block_name = next(
                (str(tag.value) for tag in item if int(tag.code) == 2),
                "",
            )
            content = []
        elif code == 0 and value == "ENDBLK" and block_tags is not None:
            blocks.append((block_name, block_tags, content))
            block_tags = None
            content = []
        elif block_tags is not None:
            content.append(list(item))
    return blocks


def _split_entities(section_items: list[Any]) -> list[list[Any]]:
    entities: list[list[Any]] = []
    for item in section_items:
        if not item or int(item[0].code) != 0:
            continue
        kind = str(item[0].value).upper()
        if kind in {"SECTION", "ENDSEC", "EOF"}:
            continue
        entities.append(list(item))
    return entities


def _anonymous_block_labels(
    blocks: list[tuple[str, list[Any], list[list[Any]]]],
    labels: dict[str, str],
) -> dict[str, str]:
    result: dict[str, str] = {}
    for name, block_tags, content in blocks:
        if not _is_anonymous_block(name) or _is_layout_block(name):
            continue
        stable_block = _canonical_tags(
            block_tags, anonymous_blocks=labels
        )
        # The block name itself must not participate in its content label.
        stable_block = [
            tag for tag in stable_block if not (tag[0] == 2)
        ]
        stable_content = sorted(
            (
                _canonical_tags(entity, anonymous_blocks=labels)
                for entity in content
            ),
            key=_json_key,
        )
        payload = _json_key([stable_block, stable_content])
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        result[name] = f"@anonymous:{digest}"
    return result


def _canonical_document(doc: Drawing) -> dict[str, Any]:
    collector = tagwriter.TagCollector(write_handles=False)
    doc.export_sections(collector)
    sections = loader.load_dxf_structure(collector.tags)

    raw_blocks = _split_blocks(sections.get("BLOCKS", []))
    labels: dict[str, str] = {}
    # One pass resolves the usual anonymous dimension blocks.  A second pass
    # lets nested anonymous references settle to their content-based labels.
    for _ in range(2):
        next_labels = _anonymous_block_labels(raw_blocks, labels)
        if next_labels == labels:
            break
        labels = next_labels

    blocks: list[Any] = []
    for name, block_tags, content in raw_blocks:
        if _is_layout_block(name):
            continue  # model space is represented by ENTITIES below
        stable_name = labels.get(name, name)
        stable_block = _canonical_tags(block_tags, anonymous_blocks=labels)
        if _is_anonymous_block(name):
            stable_block = [tag for tag in stable_block if tag[0] != 2]
        stable_content = sorted(
            (
                _canonical_tags(entity, anonymous_blocks=labels)
                for entity in content
            ),
            key=_json_key,
        )
        blocks.append([stable_name, stable_block, stable_content])

    entities = sorted(
        (
            _canonical_tags(item, anonymous_blocks=labels)
            for item in _split_entities(sections.get("ENTITIES", []))
        ),
        key=_json_key,
    )
    blocks.sort(key=_json_key)

    classes = sorted(
        (
            _canonical_tags(item)
            for item in sections.get("CLASSES", [])
            if item and int(item[0].code) == 0
            and str(item[0].value).upper() == "CLASS"
        ),
        key=_json_key,
    )
    tables = sorted(
        (
            [table_type, entry]
            for table_type, entry in _table_entries(sections.get("TABLES", []))
        ),
        key=_json_key,
    )

    return {
        "schema": 1,
        "header": _header_values(sections.get("HEADER", [])),
        "classes": classes,
        "tables": tables,
        "blocks": blocks,
        "entities": entities,
    }


def dxf_semantic_hash_doc(doc: Drawing) -> str:
    """Return a stable SHA-256 for an already-parsed ezdxf ``Drawing``."""
    try:
        canonical = _canonical_document(doc)
        payload = json.dumps(
            canonical,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()
    except SemanticHashError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SemanticHashError(
            f"DXF 语义规范化失败: {type(exc).__name__}: {exc}"
        ) from exc


def dxf_semantic_hash(path: Path) -> str:
    """Return a stable SHA-256 for the CAD content in ``path``."""
    path = Path(path)
    if path.suffix.lower() != ".dxf":
        raise ValueError(f"不是 DXF 文件: {path}")
    doc = _read_dxf(path)
    return dxf_semantic_hash_doc(doc)
