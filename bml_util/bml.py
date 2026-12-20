"""Unpack and repack Phantom Star Online .bml archives.

Layout (big-endian, from zeroz41/pso-decomp, src/pso/system/BmlResource.cpp
and include/pso/system/BmlResource.h):

    Header (0x40 bytes)
        0x00  u32   zero
        0x04  u32   record count            (ignored by the game, which uses a
                                              hard-coded descriptor; kept here so
                                              the file is self-describing)
        0x08  u8    compressed  (0x50 -> model/motion blobs are PRS-compressed)
        0x09  u8    small       (non-zero -> 0x20 block alignment + embedded
                                              textures; otherwise 0x800 and
                                              textures live in separate files)
        0x0A..0x3F  padding

    Record (0x40 bytes each, starting at 0x40)
        0x00  char[32]  name (NUL-terminated)
        0x20  u32       size     (bytes stored on disc for this blob)
        0x24  u32       padding
        0x28  u32       rawSize  (decompressed size)
        0x2C  u32       texSize  (small mode only: bytes for the embedded GVM)
        0x30..0x3F      padding

    Data region
        Starts at the header size rounded up to 0x800. Each blob is followed by
        padding up to the block alignment (0x20 small, else 0x800). In small
        mode a record with texSize != 0 is immediately followed by its texture
        blob (also block-aligned). Textures are ALWAYS PRS-compressed; model and
        motion blobs are PRS-compressed only when the compressed flag is set.
"""

import os
import struct
import sys

import prs

HEADER_SIZE = 0x40
RECORD_SIZE = 0x40
SECTOR = 0x800
COMPRESSED_FLAG = 0x50

_HEADER = struct.Struct(">4xIBB54x")          # count, compressed, small
_RECORD = struct.Struct(">32sI4xII16x")       # name, size, rawSize, texSize


def _align(value, alignment):
    return (value + alignment - 1) // alignment * alignment


def _texture_name(blob_name):
    return os.path.splitext(blob_name)[0] + ".gvm"


# --------------------------------------------------------------------------- #
# Unpacking
# --------------------------------------------------------------------------- #

def unpack_bml(filename, unpack_dir):
    """Extract an archive into ``unpack_dir`` and write an order file.

    Returns the list of extracted entries, each a dict with ``filename`` and
    ``bytes`` (the decompressed contents).
    """
    with open(filename, "rb") as f:
        data = f.read()

    count, compressed_flag, small_flag = _HEADER.unpack_from(data, 0)
    compressed = compressed_flag == COMPRESSED_FLAG
    small = small_flag != 0
    block = 0x20 if small else SECTOR

    records = []
    for index in range(count):
        name_raw, size, raw_size, tex_size = _RECORD.unpack_from(
            data, HEADER_SIZE + index * RECORD_SIZE
        )
        records.append({
            "name": name_raw.split(b"\0", 1)[0].decode("ascii"),
            "size": size,
            "tex_size": tex_size,
        })

    os.makedirs(unpack_dir, exist_ok=True)
    pos = _align(HEADER_SIZE + count * RECORD_SIZE, SECTOR)
    extracted = []
    order = []

    for record in records:
        blob = data[pos:pos + record["size"]]
        pos = _align(pos + record["size"], block)
        raw = prs.prs_decompress(blob) if compressed else blob
        _write_file(unpack_dir, record["name"], raw)
        extracted.append({"filename": record["name"], "bytes": raw})

        texture_name = ""
        if small and record["tex_size"]:
            tex_blob = data[pos:pos + record["tex_size"]]
            pos = _align(pos + record["tex_size"], block)
            tex_raw = prs.prs_decompress(tex_blob)      # always compressed
            texture_name = _texture_name(record["name"])
            _write_file(unpack_dir, texture_name, tex_raw)
            extracted.append({"filename": texture_name, "bytes": tex_raw})

        order.append((record["name"], texture_name))

    _write_order_file(unpack_dir, compressed, small, order)
    return extracted


def _write_file(unpack_dir, name, payload):
    path = os.path.join(unpack_dir, name)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "wb") as out:
        out.write(payload)


def _write_order_file(unpack_dir, compressed, small, order):
    path = os.path.join(unpack_dir, "order.txt")
    with open(path, "w") as out:
        out.write("# PSO BML order file\n")
        out.write(f"compressed {int(compressed)}\n")
        out.write(f"small {int(small)}\n")
        out.write("# one record per line: <blob>[<TAB><embedded texture>]\n")
        for blob_name, texture_name in order:
            line = blob_name
            if texture_name:
                line += "\t" + texture_name
            out.write(line + "\n")


# --------------------------------------------------------------------------- #
# Packing
# --------------------------------------------------------------------------- #

def _read_order_file(order_file):
    compressed = True
    small = False
    records = []
    with open(order_file, "r") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key = line.strip().split()
            if key[0] == "compressed":
                compressed = key[1] != "0"
            elif key[0] == "small":
                small = key[1] != "0"
            else:
                parts = line.split("\t")
                blob_name = parts[0].strip()
                texture_name = parts[1].strip() if len(parts) > 1 else ""
                records.append((blob_name, texture_name))
    return compressed, small, records


def pack_bml(unpack_dir, filename, order_file):
    """Build ``filename`` from the files in ``unpack_dir`` per ``order_file``."""
    compressed, small, record_order = _read_order_file(order_file)
    block = 0x20 if small else SECTOR

    entries = []
    for blob_name, texture_name in record_order:
        raw = _read_file(unpack_dir, blob_name)
        disk = prs.prs_compress(raw) if compressed else raw

        tex_disk = b""
        if small and texture_name:
            tex_raw = _read_file(unpack_dir, texture_name)
            tex_disk = prs.prs_compress(tex_raw)        # always compressed

        entries.append({
            "name": blob_name,
            "disk": disk,
            "raw_size": len(raw),
            "tex_disk": tex_disk,
        })

    header = _HEADER.pack(
        len(entries), COMPRESSED_FLAG if compressed else 0, 1 if small else 0
    )

    record_table = bytearray()
    for entry in entries:
        record_table += _RECORD.pack(
            entry["name"].encode("ascii")[:32],
            len(entry["disk"]),
            entry["raw_size"],
            len(entry["tex_disk"]),
        )

    out = bytearray(header + record_table)
    out += b"\x00" * (_align(len(out), SECTOR) - len(out))

    for entry in entries:
        out += entry["disk"]
        out += b"\x00" * (_align(len(out), block) - len(out))
        if entry["tex_disk"]:
            out += entry["tex_disk"]
            out += b"\x00" * (_align(len(out), block) - len(out))

    out += b"\x00" * (_align(len(out), SECTOR) - len(out))

    with open(filename, "wb") as f:
        f.write(out)
    print(f"Packed {len(entries)} records -> {filename} ({len(out)} bytes)")


def _read_file(unpack_dir, name):
    with open(os.path.join(unpack_dir, name), "rb") as f:
        return f.read()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main(argv):
    if len(argv) >= 3 and argv[1] == "unpack":
        src = argv[2]
        out_dir = argv[3] if len(argv) >= 4 else os.path.splitext(src)[0]
        entries = unpack_bml(src, out_dir)
        print(f"Extracted {len(entries)} files to {out_dir}/")
        return 0

    if len(argv) >= 4 and argv[1] == "pack":
        in_dir, out_bml = argv[2], argv[3]
        order = argv[4] if len(argv) >= 5 else os.path.join(in_dir, "order.txt")
        pack_bml(in_dir, out_bml, order)
        return 0

    # Legacy form: "bml.py <file.bml> [-p <new.bml> <order.txt>]"
    if len(argv) >= 2 and os.path.exists(argv[1]):
        src = argv[1]
        out_dir = os.path.splitext(src)[0]
        unpack_bml(src, out_dir)
        print(f"Extracted to {out_dir}/")
        if len(argv) >= 5 and argv[2] == "-p":
            pack_bml(out_dir, argv[3], argv[4])
        return 0

    print(
        "Usage:\n"
        "  python bml.py unpack <file.bml> [out_dir]\n"
        "  python bml.py pack   <in_dir> <out.bml> [order.txt]"
    )
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
