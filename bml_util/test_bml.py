import os
import random
import shutil
import struct
import sys

import prs
import bml


def test_prs_roundtrip():
    rng = random.Random(1234)
    cases = [
        b"",
        b"A",
        b"AAAAAAAAAAAAAAAAAAAAAAAA",                     # RLE / overlap
        b"abcabcabcabcabcabcabc",                        # short repeats
        bytes(rng.randrange(256) for _ in range(5000)),  # incompressible
        (b"The quick brown fox. " * 400),                # long repeats
        bytes([rng.choice([0, 0, 0, 1, 255]) for _ in range(20000)]),
        os.urandom(64 * 1024),
    ]
    # A blob that begins with 0x00, which the old zero-scan unpacker mishandled.
    cases.append(b"\x00\x00\x00\x01njcm" + os.urandom(2000))
    for i, data in enumerate(cases):
        comp = prs.prs_compress(data)
        back = prs.prs_decompress(comp)
        assert back == data, f"PRS case {i} failed ({len(data)} bytes)"
    print(f"PRS round-trip OK ({len(cases)} cases)")


def _make_source(dir_path, files):
    if os.path.exists(dir_path):
        shutil.rmtree(dir_path)
    os.makedirs(dir_path)
    for name, payload in files.items():
        with open(os.path.join(dir_path, name), "wb") as f:
            f.write(payload)


def _write_order(dir_path, compressed, small, records):
    with open(os.path.join(dir_path, "order.txt"), "w") as f:
        f.write(f"compressed {int(compressed)}\n")
        f.write(f"small {int(small)}\n")
        for blob, tex in records:
            f.write(blob + (("\t" + tex) if tex else "") + "\n")


def test_bml_cycle(compressed, small):
    tag = f"c{int(compressed)}_s{int(small)}"
    src = f"/tmp/src_{tag}"
    bml_path = f"/tmp/arc_{tag}.bml"
    out = f"/tmp/out_{tag}"

    body = b"NJCM" + b"\x11\x22\x33\x44" * 300 + b"model-tail"
    arm = b"NJCM" + bytes(range(256)) * 10
    walk = b"NJTL-motion" + b"\x00\x01\x02\x03" * 120
    tex_body = b"GVMH" + (b"texel" * 500)
    tex_arm = b"GVMH" + os.urandom(1500)

    files = {"body.nj": body, "arm.nj": arm, "walk.njm": walk}
    if small:
        files["body.gvm"] = tex_body
        files["arm.gvm"] = tex_arm
        records = [("body.nj", "body.gvm"), ("arm.nj", "arm.gvm"), ("walk.njm", "")]
    else:
        records = [("body.nj", ""), ("arm.nj", ""), ("walk.njm", "")]

    _make_source(src, files)
    _write_order(src, compressed, small, records)

    bml.pack_bml(src, bml_path, os.path.join(src, "order.txt"))

    # Verify header bytes match the decomp's expectations.
    with open(bml_path, "rb") as f:
        head = f.read(0x40)
    count, comp_flag, small_flag = struct.unpack_from(">4xIBB54x", head, 0)
    assert count == len(records), f"{tag}: count {count}"
    assert comp_flag == (0x50 if compressed else 0), f"{tag}: compressed flag"
    assert small_flag == (1 if small else 0), f"{tag}: small flag"

    # Unpack and confirm every blob matches the original bytes.
    bml.unpack_bml(bml_path, out)
    for name, payload in files.items():
        with open(os.path.join(out, name), "rb") as f:
            assert f.read() == payload, f"{tag}: {name} mismatch"

    # Repack from the extracted folder+order; second archive loads identically.
    bml_path2 = f"/tmp/arc_{tag}_2.bml"
    out2 = f"/tmp/out_{tag}_2"
    bml.pack_bml(out, bml_path2, os.path.join(out, "order.txt"))
    bml.unpack_bml(bml_path2, out2)
    for name, payload in files.items():
        with open(os.path.join(out2, name), "rb") as f:
            assert f.read() == payload, f"{tag}: {name} mismatch (2nd cycle)"

    print(f"BML cycle OK: {tag}")


if __name__ == "__main__":
    test_prs_roundtrip()
    for compressed in (True, False):
        for small in (True, False):
            test_bml_cycle(compressed, small)
    print("ALL TESTS PASSED")
