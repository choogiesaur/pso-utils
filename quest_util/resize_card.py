#!/usr/bin/env python3
"""Grow a GameCube memory card image (saves/card_a.raw) to a larger size, keeping every save.

usage: python resize_card.py CARD.raw [--mbits {8,16,32,64}] [--out NEW.raw]

The port reads a card's size from its file (runtime/src/exi.c), up to 64 Mbit / 1019 blocks. A card
made at 4 Mbit (59 blocks) soon runs out of room for download quests; this rewrites it as a larger
card so the game sees more free blocks. Every existing file stays exactly where it is: only the
header's size field, the block allocation table's free-block count and the checksums change, and
erased (0xFF) blocks are appended. Growing only; the tool refuses to shrink a card (that loses data).

Without --out the card is rewritten in place after a backup (CARD.before-resize.raw)."""
import argparse
import os
import shutil
import struct
import sys

BLOCK = 0x2000


def checksum(data):
    """the CARD checksum pair (runtime/src/exi.c card_checksum)"""
    c1 = c2 = 0
    for i in range(0, len(data), 2):
        w = (data[i] << 8) | data[i + 1]
        c1 = (c1 + w) & 0xFFFF
        c2 = (c2 + (~w & 0xFFFF)) & 0xFFFF
    if c1 == 0xFFFF:
        c1 = 0
    if c2 == 0xFFFF:
        c2 = 0
    return struct.pack(">HH", c1, c2)


def s16(v):
    return v - 0x10000 if v & 0x8000 else v


def pick(card, a, b, sum_off, sum_len, ctr_off, sum_at):
    """the valid copy with the newer update counter (directory or BAT)"""
    best = None
    for blk in (a, b):
        d = card[blk * BLOCK:(blk + 1) * BLOCK]
        ok = checksum(d[sum_off:sum_off + sum_len]) == d[sum_at:sum_at + 4]
        ctr = s16(struct.unpack(">H", d[ctr_off:ctr_off + 2])[0])
        if ok and (best is None or ctr > best[1]):
            best = (bytearray(d), ctr)
    if best is None:
        sys.exit("the card's directory or allocation table is damaged (both copies fail their checksum)")
    return best


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("card")
    ap.add_argument("--mbits", type=int, default=64, choices=[8, 16, 32, 64],
                    help="target size in Mbit (default 64 = 1019 blocks)")
    ap.add_argument("--out", help="write the result here (default: the card itself, after a backup)")
    args = ap.parse_args()

    card = bytearray(open(args.card, "rb").read())
    if len(card) < 5 * BLOCK or len(card) % BLOCK:
        sys.exit("%s is not a memory card image (%d bytes)" % (args.card, len(card)))
    old_total = len(card) // BLOCK
    new_size = args.mbits * 0x20000
    new_total = new_size // BLOCK
    if new_size <= len(card):
        sys.exit("%s already holds %d blocks; --mbits %d would be %d blocks (this tool only grows a card)"
                 % (args.card, old_total - 5, args.mbits, new_total - 5))

    dirb, dctr = pick(card, 1, 2, 0, 0x1FFC, 0x1FFA, 0x1FFC)
    bat, bctr = pick(card, 3, 4, 4, 0x1FFC, 4, 0)

    def bat_get(blk):
        return struct.unpack(">H", bat[0x0A + (blk - 5) * 2:0x0C + (blk - 5) * 2])[0]

    # a block is in use when its BAT entry is non-zero; new blocks are all free (0)
    used = sum(1 for b in range(5, old_total) if bat_get(b) != 0)
    new_free = (new_total - 5) - used
    last = max([4] + [b for b in range(5, old_total) if bat_get(b) != 0])

    # grow the image: existing bytes unchanged, the new blocks all 0xFF (erased)
    card += b"\xff" * (new_size - len(card))

    # header: the size field (Mbit) and the header checksum over bytes 0..0x1FC
    card[0x22:0x24] = struct.pack(">H", args.mbits)
    card[0x1FC:0x200] = checksum(card[0:0x1FC])

    # the authoritative directory and BAT, refreshed and written into both copies
    bat[6:8] = struct.pack(">H", new_free)
    bat[8:10] = struct.pack(">H", last)
    bctr = (bctr + 1) & 0xFFFF
    bat[4:6] = struct.pack(">H", bctr)
    bat[0:4] = checksum(bat[4:0x2000])
    dctr = (dctr + 1) & 0xFFFF
    dirb[0x1FFA:0x1FFC] = struct.pack(">H", dctr)
    dirb[0x1FFC:0x2000] = checksum(dirb[0:0x1FFC])
    for k in (1, 2):
        card[k * BLOCK:(k + 1) * BLOCK] = dirb
    for k in (3, 4):
        card[k * BLOCK:(k + 1) * BLOCK] = bat

    out = args.out or args.card
    if not args.out:
        backup = os.path.splitext(args.card)[0] + ".before-resize.raw"
        shutil.copyfile(args.card, backup)
        print("  backup: %s" % backup)
    open(out, "wb").write(card)
    print("RESULT: %s is now %d Mbit, %d blocks (%d free, %d used), was %d blocks"
          % (out, args.mbits, new_total - 5, new_free, used, old_total - 5))


if __name__ == "__main__":
    main()
