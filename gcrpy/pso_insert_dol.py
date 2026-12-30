#!/usr/bin/env python3
"""pso_insert_dol - install a rebuilt PsoV3.dol into a PSO Plus GameCube ISO.

The game executable on a *Phantasy Star Online Episode I & II Plus* disc is the
FST file ``PsoV3.dol`` (the disc's boot DOL is only ``sys/main.dol``, a small
loader). Swapping in a DOL you built from the decompilation therefore means
replacing that one file and repacking the image.

That alone is not enough. ``movie.rel`` is a run-time **code** module the game
links against ``PsoV3.dol`` as it boots (it plays the opening/title movies). It
holds 393 relocations into the DOL -- branches and lis/addi address loads --
whose targets are absolute addresses baked in for the *retail* DOL. A DOL you
rebuild is almost never byte-identical: adding or changing code shifts the
addresses of everything after it, so those relocations now point into the wrong
place. The symptom is exactly a black screen that freezes where the title
movies should play. This tool rewrites ``movie.rel``'s DOL-relocation addends
from their old addresses to the new ones so the module links correctly again.

The old->new address map is built from two decompilation artifacts:

  * ``--symbols`` -- ``config/GPOE8P/psov3/symbols.txt``: every DOL symbol's
    *old* (retail) address and size. These are the addresses the shipped
    ``movie.rel`` was linked against.
  * ``--elf`` -- ``build/GPOE8P/psov3.elf``: the ELF next to the DOL you just
    built; its symbol table gives each symbol's *new* address.

For each DOL-targeting relocation, the tool finds the symbol that contains the
old addend, then rewrites the addend to that symbol's new address plus the same
offset. A relocation whose address did not move is left as it was, so the patch
is a no-op when the DOL happens to match -- "as necessary".

No third-party dependencies; only the Python standard library and gcrpy's own
``GameCubeImage``.

Example
-------
    python3 pso_insert_dol.py \
        --iso  "Phantasy Star Online Episode I & II Plus (USA).iso" \
        --dol  ../../pso-decomp/build/GPOE8P/psov3.dol \
        --elf  ../../pso-decomp/build/GPOE8P/psov3.elf \
        --symbols ../../pso-decomp/config/GPOE8P/psov3/symbols.txt \
        --out  pso-plus-modded.iso
"""
from __future__ import annotations

import argparse
import bisect
import os
import re
import struct
import sys

# gcrpy sits next to this file; reuse its disc model for FST parse/repack.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gcrpy  # noqa: E402


# --------------------------------------------------------------------------- #
# Symbol maps
# --------------------------------------------------------------------------- #
_SYM_LINE = re.compile(r"^\s*(\S+)\s*=\s*\.[\w.$]+:0x([0-9A-Fa-f]+)\s*;")
_SYM_SIZE = re.compile(r"size:0x([0-9A-Fa-f]+)")


def load_old_symbols(path: str) -> dict[str, tuple[int, int]]:
    """Parse decomp ``symbols.txt`` into name -> (address, size).

    Lines look like ``OSReport = .text:0x80371DF8; // type:function size:0x1A8``.
    A missing size is recorded as 0.
    """
    out: dict[str, tuple[int, int]] = {}
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = _SYM_LINE.match(line)
            if not m:
                continue
            name = m.group(1)
            addr = int(m.group(2), 16)
            sm = _SYM_SIZE.search(line)
            out[name] = (addr, int(sm.group(1), 16) if sm else 0)
    if not out:
        raise SystemExit(f"No symbols parsed from {path!r}; is it a decomp symbols.txt?")
    return out


def load_new_symbols_from_elf(path: str) -> dict[str, int]:
    """Parse an ELF32 big-endian symbol table into name -> address.

    Only the standard library is used: the ELF header locates the section
    header table, from which ``.symtab`` and its string table are read.
    """
    with open(path, "rb") as f:
        data = f.read()
    if data[:4] != b"\x7fELF":
        raise SystemExit(f"{path!r} is not an ELF file.")
    if data[4] != 1:  # EI_CLASS: 1 == ELFCLASS32
        raise SystemExit("Only 32-bit ELF is supported (PowerPC GameCube).")
    endian = ">" if data[5] == 2 else "<"  # EI_DATA: 2 == big-endian

    (e_shoff,) = struct.unpack_from(endian + "I", data, 0x20)
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from(endian + "HHH", data, 0x2E)

    def section(i: int):
        base = e_shoff + i * e_shentsize
        # sh_name, sh_type, sh_flags, sh_addr, sh_offset, sh_size, sh_link, sh_info
        return struct.unpack_from(endian + "IIIIIIII", data, base)

    symtab = None
    for i in range(e_shnum):
        sh = section(i)
        if sh[1] == 2:  # SHT_SYMTAB
            symtab = sh
            break
    if symtab is None:
        raise SystemExit(f"{path!r} has no .symtab (is it a linked, unstripped ELF?).")

    _, _, _, _, sym_off, sym_size, sym_link, _ = symtab
    str_sh = section(sym_link)
    str_off, str_size = str_sh[4], str_sh[5]
    strtab = data[str_off: str_off + str_size]

    out: dict[str, int] = {}
    count = sym_size // 16  # Elf32_Sym is 16 bytes
    for i in range(count):
        base = sym_off + i * 16
        st_name, st_value, _st_size, _st_info, _st_other, st_shndx = struct.unpack_from(
            endian + "IIIBBH", data, base
        )
        if st_name == 0 or st_shndx == 0:  # unnamed or undefined
            continue
        end = strtab.find(b"\x00", st_name)
        name = strtab[st_name:end].decode("latin-1")
        # First definition wins; ignore later duplicates (e.g. local labels).
        out.setdefault(name, st_value)
    if not out:
        raise SystemExit(f"No symbols found in {path!r}.")
    return out


class AddressRemapper:
    """Translate an old DOL address to its address in the rebuilt DOL."""

    def __init__(self, old: dict[str, tuple[int, int]], new: dict[str, int]):
        # Keep only symbols that exist in both maps, sorted by old address.
        shared = [
            (addr, size, name)
            for name, (addr, size) in old.items()
            if name in new
        ]
        shared.sort()
        self._addrs = [a for a, _, _ in shared]
        self._entries = shared
        self._new = new
        if not self._addrs:
            raise SystemExit(
                "The symbol maps share no names; check that --symbols and --elf "
                "come from the same project."
            )

    def remap(self, old_addr: int) -> tuple[int, str, bool]:
        """Return (new_addr, containing_symbol, covered).

        ``covered`` is False when the address falls past the end of the symbol
        it was attributed to (a gap the size table does not cover) -- still
        remapped on a best-effort basis, but worth warning about.
        """
        i = bisect.bisect_right(self._addrs, old_addr) - 1
        if i < 0:
            return old_addr, "", False
        base, size, name = self._entries[i]
        offset = old_addr - base
        covered = size == 0 or offset < size
        return self._new[name] + offset, name, covered


# --------------------------------------------------------------------------- #
# REL relocation patching
# --------------------------------------------------------------------------- #
R_DOLPHIN_NOP = 201
R_DOLPHIN_SECTION = 202
R_DOLPHIN_END = 203

# Relocation types whose addend is a target address we must translate.
_ADDR_RELOC_TYPES = {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11}


def patch_movie_rel(rel: bytearray, remap: AddressRemapper,
                    dol_module_id: int = 0, verbose: bool = False) -> dict:
    """Rewrite, in place, every relocation in `rel` that targets the DOL.

    `rel` is the raw module. Relocations are grouped by the imp table into
    per-module blocks; only the block for module `dol_module_id` (0, the DOL)
    is touched. Each entry is 8 bytes: offset(u16) type(u8) section(u8)
    addend(u32), big-endian. Only the 4-byte addend is changed.
    """
    def u32(o: int) -> int:
        return struct.unpack_from(">I", rel, o)[0]

    imp_off = u32(0x28)
    imp_size = u32(0x2C)

    stats = {"changed": 0, "unchanged": 0, "uncovered": 0, "blocks": 0}

    for i in range(imp_size // 8):
        module_id = u32(imp_off + i * 8)
        reloc_off = u32(imp_off + i * 8 + 4)
        if module_id != dol_module_id:
            continue
        stats["blocks"] += 1
        o = reloc_off
        while True:
            rtype = rel[o + 2]
            if rtype == R_DOLPHIN_END:
                break
            if rtype in (R_DOLPHIN_SECTION, R_DOLPHIN_NOP):
                o += 8
                continue
            if rtype in _ADDR_RELOC_TYPES:
                old_addr = struct.unpack_from(">I", rel, o + 4)[0]
                new_addr, name, covered = remap.remap(old_addr)
                if not covered:
                    stats["uncovered"] += 1
                    if verbose:
                        print(f"  warn: 0x{old_addr:08X} not inside a known symbol "
                              f"(nearest: {name or '<none>'})", file=sys.stderr)
                if new_addr != old_addr:
                    struct.pack_into(">I", rel, o + 4, new_addr)
                    stats["changed"] += 1
                    if verbose:
                        print(f"  0x{old_addr:08X} -> 0x{new_addr:08X}  ({name})")
                else:
                    stats["unchanged"] += 1
            o += 8

    if stats["blocks"] == 0:
        raise SystemExit(
            f"movie.rel has no relocation block for module {dol_module_id} "
            "(the DOL); nothing to patch -- is this really movie.rel?"
        )
    return stats


# --------------------------------------------------------------------------- #
# Disc helpers
# --------------------------------------------------------------------------- #
def find_entry(img: "gcrpy.GameCubeImage", name: str):
    """Find a file in the FST by name, case-insensitively (matches basename or
    full path)."""
    low = name.lower()
    for e in img.files():
        if e.name.lower() == low or e.path.lower() == low:
            return e
    return None


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="pso_insert_dol",
        description="Insert a rebuilt PsoV3.dol into a PSO Plus ISO and patch "
                    "movie.rel's DOL relocations so the title movies still play.",
    )
    ap.add_argument("--iso", required=True, help="Source PSO Plus GameCube ISO/GCM.")
    ap.add_argument("--dol", required=True, help="The rebuilt PsoV3.dol to install.")
    ap.add_argument("--out", required=True, help="Output ISO to write (must differ from --iso).")
    ap.add_argument("--symbols", help="decomp symbols.txt (old DOL addresses). "
                                      "Required unless --no-movie-patch.")
    ap.add_argument("--elf", help="rebuilt psov3.elf (new DOL addresses). "
                                  "Required unless --no-movie-patch.")
    ap.add_argument("--dol-name", default="PsoV3.dol",
                    help="FST name of the game DOL (default: PsoV3.dol).")
    ap.add_argument("--movie-name", default="movie.rel",
                    help="FST name of the movie module (default: movie.rel).")
    ap.add_argument("--no-movie-patch", action="store_true",
                    help="Only replace the DOL; do not touch movie.rel.")
    ap.add_argument("--pad", action="store_true",
                    help="Pad the output to the full 1.4 GB disc size (max "
                         "compatibility). Default: trimmed image.")
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="List every relocation that changes.")
    args = ap.parse_args(argv)

    if os.path.abspath(args.out) == os.path.abspath(args.iso):
        raise SystemExit("--out must differ from --iso.")
    if not args.no_movie_patch and not (args.symbols and args.elf):
        raise SystemExit("--symbols and --elf are required to patch movie.rel "
                         "(or pass --no-movie-patch).")

    dol_bytes = open(args.dol, "rb").read()
    if not dol_bytes:
        raise SystemExit(f"{args.dol!r} is empty.")

    print(f"Opening {os.path.basename(args.iso)} ...")
    img = gcrpy.GameCubeImage(args.iso)
    print(f"  {img.title} [{img.game_code}]  {len(img.files())} files")

    dol_entry = find_entry(img, args.dol_name)
    if dol_entry is None:
        raise SystemExit(f"{args.dol_name!r} not found in the disc's FST.")
    print(f"  {args.dol_name}: FST #{dol_entry.index}, "
          f"{gcrpy.human_size(dol_entry.size)} -> {gcrpy.human_size(len(dol_bytes))}")

    # gcrpy.repack takes each replacement as a path or as the file's bytes.
    replacements = {dol_entry.index: args.dol}

    if not args.no_movie_patch:
        movie_entry = find_entry(img, args.movie_name)
        if movie_entry is None:
            raise SystemExit(f"{args.movie_name!r} not found in the disc's FST.")
        print(f"  {args.movie_name}: FST #{movie_entry.index}, "
              f"{gcrpy.human_size(movie_entry.size)}")

        print("Building old->new DOL address map ...")
        old = load_old_symbols(args.symbols)
        new = load_new_symbols_from_elf(args.elf)
        remap = AddressRemapper(old, new)
        print(f"  {len(old)} old symbols, {len(new)} new symbols")

        # Read movie.rel straight out of the image, patch its DOL relocations in
        # memory, and hand the patched bytes to the repack -- no temp file.
        with open(img.path, "rb") as f:
            f.seek(movie_entry.offset)
            rel = bytearray(f.read(movie_entry.size))

        print("Patching movie.rel DOL relocations ...")
        stats = patch_movie_rel(rel, remap, verbose=args.verbose)
        print(f"  {stats['changed']} relocation(s) remapped, "
              f"{stats['unchanged']} unchanged"
              + (f", {stats['uncovered']} outside any known symbol (see warnings)"
                 if stats["uncovered"] else ""))

        replacements[movie_entry.index] = bytes(rel)

    print(f"Repacking -> {os.path.basename(args.out)} ...")
    plan = img.repack(args.out, replacements=replacements, pad_to_disc=args.pad)
    print(f"  wrote {gcrpy.human_size(plan.total_len)}"
          + (" (padded to disc size)" if args.pad else ""))

    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
