from __future__ import annotations

from pathlib import Path

import ezdxf


ROOT = Path(r"C:\Users\abc\AppData\Local\Temp\xzrk-smoke\inbox-rebuild-scatter")
FILES = (ROOT / "SMOKE_GROUP.dxf", ROOT / "SMOKE_GROUP_2.dxf")


def entity_data(entity) -> dict:
    return entity.dxf.all_existing_dxf_attribs()


def main() -> None:
    docs = [ezdxf.readfile(str(path)) for path in FILES]
    for path, doc in zip(FILES, docs):
        msp = list(doc.modelspace())
        print(path.name)
        print("version", doc.dxfversion)
        print(
            "header",
            {
                key: doc.header.get(key)
                for key in (
                    "$INSUNITS",
                    "$INSBASE",
                    "$MEASUREMENT",
                    "$TDCREATE",
                    "$TDUPDATE",
                    "$FINGERPRINTGUID",
                    "$VERSIONGUID",
                )
            },
        )
        print("entities", [(e.dxftype(), e.dxf.handle, e.dxf.owner) for e in msp[:5]])
        print("blocks", [(b.name, len(b)) for b in doc.blocks][:20])

    for index, (left, right) in enumerate(zip(docs[0].modelspace(), docs[1].modelspace())):
        left_data = entity_data(left)
        right_data = entity_data(right)
        left_sorted = sorted(left_data.items())
        right_sorted = sorted(right_data.items())
        if left_sorted != right_sorted:
            print("first modelspace entity diff", index, left.dxftype())
            left_keys = set(left_data)
            right_keys = set(right_data)
            print("only left", {k: left_data[k] for k in left_keys - right_keys})
            print("only right", {k: right_data[k] for k in right_keys - left_keys})
            print(
                "changed",
                {
                    k: (left_data[k], right_data[k])
                    for k in left_keys & right_keys
                    if left_data[k] != right_data[k]
                },
            )
            break

    left_insert = next((e for e in docs[0].modelspace() if e.dxftype() == "INSERT"), None)
    if left_insert is not None:
        name = left_insert.dxf.name
        print("insert", name, "attribs", left_insert.dxf.all_existing_dxf_attribs())
        print("attribs", [a.dxf.all_existing_dxf_attribs() for a in left_insert.attribs])
        block = docs[0].blocks.get(name)
        print("block", block.name, len(block))
        print("block block_record", block.block.dxf.all_existing_dxf_attribs())
        for entity in list(block)[:3]:
            print("block entity", entity.dxftype(), entity_data(entity))
            print("xdata", entity.xdata.data if entity.xdata else None)


if __name__ == "__main__":
    main()
