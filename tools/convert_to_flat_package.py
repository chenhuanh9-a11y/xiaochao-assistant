"""Convert a ZIP-based .xingtu-map/.xingtu-route archive into a flat non-nested XTPK container.

Why: .xingtu-map archives contain 80-285 .npz files (each .npz is itself a ZIP).
Cloud drives (e.g. Quark) may block outer ZIP files containing hundreds of nested ZIPs.
The flat XTPK v1 container stores raw entries sequentially with a JSON index and custom
magic header (XTPK\\x01\\x00\\x00\\x00), so it is NOT a ZIP archive while preserving
100% byte-for-byte internal files and manifest SHA256 integrity.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import struct
import zipfile
import zlib

FLAT_MAGIC = b"XTPK\x01\x00\x00\x00"
FLAT_SCHEMA = "xingtu-flat-package-v1"


def convert_zip_to_flat(src: Path, dst: Path, *, resource_version: str | None = None) -> dict:
    payloads: dict[str, bytes] = {}
    with zipfile.ZipFile(src, "r") as zf:
        for info in zf.infolist():
            if not info.is_dir():
                payloads[info.filename] = zf.read(info.filename)

    if resource_version:
        manifest = json.loads(payloads["manifest.json"].decode("utf-8"))
        manifest["resourceVersion"] = resource_version
        payloads["manifest.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    names = sorted(payloads.keys())
    entries = []
    stored_blobs: list[bytes] = []
    offset = 0
    for name in names:
        raw = payloads[name]
        comp = zlib.compress(raw, level=6)
        if len(comp) + 64 < len(raw):
            blob, codec = comp, "zlib"
        else:
            blob, codec = raw, "raw"
        entries.append({"name": name, "offset": offset, "size": len(raw), "storedSize": len(blob), "codec": codec})
        stored_blobs.append(blob)
        offset += len(blob)

    header_bytes = json.dumps({"schema": FLAT_SCHEMA, "entries": entries}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    with tmp.open("wb") as out:
        out.write(FLAT_MAGIC)
        out.write(struct.pack("<I", len(header_bytes)))
        out.write(header_bytes)
        for blob in stored_blobs:
            out.write(blob)
    tmp.replace(dst)

    h = hashlib.sha256()
    with dst.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return {
        "source": str(src),
        "output": str(dst),
        "entries": len(names),
        "bytes": dst.stat().st_size,
        "sha256": h.hexdigest().upper(),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Convert ZIP .xingtu-map to flat non-nested XTPK format.")
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--resource-version", default=None, help="Optional new resourceVersion to stamp in manifest.json")
    args = parser.parse_args(argv)
    res = convert_zip_to_flat(args.source, args.output, resource_version=args.resource_version)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
