"""Unpack and repack Phantom Star Online .bml archives.

Layout (big-endian, from zeroz41/pso-decomp, src/pso/system/BmlResource.cpp
and include/pso/system/BmlResource.h, checked against a retail archive):

    Header (0x40 bytes)
        0x00  u32   zero
        0x04  u32   record count            (the game ignores it and uses a
                                              hard-coded descriptor instead)
        0x08  u8    compressed  (0x50 -> model/motion blobs are PRS-compressed)
        0x09  u8    small       (non-zero -> 0x20 block alignment + embedded
                                              textures; otherwise 0x800 and
                                              textures live in separate files)
        0x0A..0x3F  padding

    Record (0x40 bytes each, starting at 0x40)
        0x00  char[32]  name (NUL-terminated)
        0x20  u32       size     (bytes stored on disc for this blob)
        0x24  u32       unknown  (0 / 11 / 25 in retail files; unused by the
                                  loader - preserved verbatim)
        0x28  u32       rawSize  (decompressed size)
        0x2C  u32       texSize  (small mode only: bytes for the embedded GVM)
        0x30  u8[16]    unknown  (e.g. 00008110... on models; unused by the
                                  loader - preserved verbatim)

    Data region
        Starts at the header size rounded up to 0x800. Each blob is followed by
        padding up to the block alignment (0x20 small, else 0x800). In small
        mode a record with texSize != 0 is immediately followed by its texture
        blob (also block-aligned). Textures are ALWAYS PRS-compressed; model and
        motion blobs are PRS-compressed only when the compressed flag is set.
        The file ends right after the last block - there is no extra padding.
"""

import os
import struct
import sys

import prs

HEADER_SIZE = 0x40
RECORD_SIZE = 0x40
SECTOR = 0x800
COMPRESSED_FLAG = 0x50

_HEADER = struct.Struct(">4xIBB54x")            # count, compressed, small
_RECORD = struct.Struct(">32sIIII16s")          # name, size, unk24, raw, tex, unk30

ORDER_HEADER = "# PSO BML order file"
ORDER_COLUMNS = (
    "# one record per line, tab separated: <blob> [tex=<gvm>] [unk24=<int>] [unk30=<hex>]"
)


def _align(value, alignment):
    return (value + alignment - 1) // alignment * alignment


def _pad_to(buffer, alignment):
    buffer += b"\x00" * (_align(len(buffer), alignment) - len(buffer))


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

    os.makedirs(unpack_dir, exist_ok=True)
    pos = _align(HEADER_SIZE + count * RECORD_SIZE, SECTOR)
    extracted = []
    order = []

    for index in range(count):
        name_raw, size, unk24, _raw_size, tex_size, unk30 = _RECORD.unpack_from(
            data, HEADER_SIZE + index * RECORD_SIZE
        )
        name = name_raw.split(b"\0", 1)[0].decode("ascii")

        blob = data[pos:pos + size]
        pos = _align(pos + size, block)
        raw = prs.prs_decompress(blob) if compressed else blob
        _write_file(unpack_dir, name, raw)
        extracted.append({"filename": name, "bytes": raw})

        texture_name = ""
        if small and tex_size:
            tex_blob = data[pos:pos + tex_size]
            pos = _align(pos + tex_size, block)
            tex_raw = prs.prs_decompress(tex_blob)      # always compressed
            texture_name = _texture_name(name)
            _write_file(unpack_dir, texture_name, tex_raw)
            extracted.append({"filename": texture_name, "bytes": tex_raw})

        order.append({"name": name, "tex": texture_name,
                      "unk24": unk24, "unk30": unk30})

    _write_order_file(unpack_dir, compressed, small, order)
    return extracted


def _write_file(unpack_dir, name, payload):
    path = os.path.join(unpack_dir, name)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "wb") as out:
        out.write(payload)


def _write_order_file(unpack_dir, compressed, small, order):
    with open(os.path.join(unpack_dir, "order.txt"), "w") as out:
        out.write(ORDER_HEADER + "\n")
        out.write(f"compressed {int(compressed)}\n")
        out.write(f"small {int(small)}\n")
        out.write(ORDER_COLUMNS + "\n")
        for rec in order:
            fields = [rec["name"]]
            if rec["tex"]:
                fields.append("tex=" + rec["tex"])
            fields.append(f"unk24={rec['unk24']}")
            fields.append("unk30=" + rec["unk30"].hex())
            out.write("\t".join(fields) + "\n")


# --------------------------------------------------------------------------- #
# Packing
# --------------------------------------------------------------------------- #

def _read_order_file(order_file):
    """Parse an order file into (compressed, small, records)."""
    compressed = True
    small = False
    records = []
    with open(order_file, "r") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            words = line.split()
            if len(words) == 2 and words[0] == "compressed":
                compressed = words[1] != "0"
            elif len(words) == 2 and words[0] == "small":
                small = words[1] != "0"
            else:
                records.append(_parse_record_line(line))
    return compressed, small, records


def _parse_record_line(line):
    parts = [p.strip() for p in line.split("\t")]
    rec = {"name": parts[0], "tex": "", "unk24": 0, "unk30": bytes(16)}
    for part in parts[1:]:
        if part.startswith("tex="):
            rec["tex"] = part[4:]
        elif part.startswith("unk24="):
            rec["unk24"] = int(part[6:])
        elif part.startswith("unk30="):
            rec["unk30"] = bytes.fromhex(part[6:]).ljust(16, b"\0")[:16]
        elif part:
            rec["tex"] = part       # bare second column = texture name
    return rec


def pack_bml(unpack_dir, filename, order_file):
    """Build ``filename`` from the files in ``unpack_dir`` per ``order_file``."""
    compressed, small, order = _read_order_file(order_file)
    block = 0x20 if small else SECTOR

    entries = []
    for rec in order:
        raw = _read_file(unpack_dir, rec["name"])
        disk = prs.prs_compress(raw) if compressed else raw

        tex_disk = b""
        if small and rec["tex"]:
            tex_disk = prs.prs_compress(_read_file(unpack_dir, rec["tex"]))

        entries.append({**rec, "disk": disk, "raw_size": len(raw),
                        "tex_disk": tex_disk})

    out = bytearray(_HEADER.pack(
        len(entries), COMPRESSED_FLAG if compressed else 0, 1 if small else 0
    ))
    for entry in entries:
        out += _RECORD.pack(
            entry["name"].encode("ascii")[:32],
            len(entry["disk"]),
            entry["unk24"],
            entry["raw_size"],
            len(entry["tex_disk"]),
            entry["unk30"],
        )
    _pad_to(out, SECTOR)

    for entry in entries:
        out += entry["disk"]
        _pad_to(out, block)
        if entry["tex_disk"]:
            out += entry["tex_disk"]
            _pad_to(out, block)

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
