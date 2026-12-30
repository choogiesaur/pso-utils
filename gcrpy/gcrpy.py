#!/usr/bin/env python3
"""gcrpy - a graphical GameCube ISO browser/editor.

A small Tkinter utility to open GameCube disc images (.iso / .gcm), read their
file-system table (FST), extract files, and replace files in place.

The disc-format logic is a faithful port of GCRebuilder (see TOC.cs / image.cs
in this repository), which is treated as the source of truth:

  * magic word 0x3D9F33C2 at offset 0x1C,
  * boot header fields at 0x420 (DOL), 0x424 (FST offset), 0x428 (FST size),
  * FST: root entry holds the total entry count (big-endian int32 at +0x08);
    the string table begins at total_entries * 12; each 12-byte record is
    [type:1][name_offset:3][arg1:4][arg2:4] big-endian, where a directory uses
    arg1=parent, arg2=index-past-last-child and a file uses arg1=offset,
    arg2=size (GCRebuilder.ReadImageTOC),
  * in-place replace matches GCRebuilder.Import: a file may only grow up to the
    start of the next file on disc, and the FST size field at
    fst_offset + fst_index*12 + 8 is rewritten big-endian.

No third-party dependencies; Tkinter ships with CPython.
"""
from __future__ import annotations

import io
import os
import struct
import threading
from dataclasses import dataclass, field
from typing import Callable, Optional, Union

# A repack replacement source: a path on disk, or the file's bytes in memory.
ReplacementSource = Union[str, "os.PathLike[str]", bytes, bytearray]


def _src_size(src: ReplacementSource) -> int:
    if isinstance(src, (bytes, bytearray)):
        return len(src)
    return os.path.getsize(src)


def _open_src(src: ReplacementSource):
    if isinstance(src, (bytes, bytearray)):
        return io.BytesIO(src)
    return open(src, "rb")

# On disc the magic word is the four bytes C2 33 9F 3D at offset 0x1C. Read
# big-endian that is 0xC2339F3D. (GCRebuilder reads it little-endian and so
# compares against the byte-swapped 0x3D9F33C2 — same four bytes on disc.)
GC_MAGIC = 0xC2339F3D
MAGIC_OFFSET = 0x1C
BOOT_HEADER_SIZE = 0x440
CHUNK = 0x8000             # 32 KiB I/O block
FILES_MOD = 2048          # GCRebuilder's file/region alignment (filesMod)
MAX_IMAGE_SIZE = 1459978240  # full GameCube disc (GCRebuilder's maxImageSize)


def align_up(value: int, alignment: int = FILES_MOD) -> int:
    rem = value % alignment
    return value if rem == 0 else value + (alignment - rem)


def _copy_stream(src, dst, count: int) -> int:
    """Copy exactly `count` bytes from src to dst in blocks. Returns bytes copied
    (may be short if src ends early, which is then zero-padded by the caller)."""
    copied = 0
    while copied < count:
        chunk = src.read(min(CHUNK, count - copied))
        if not chunk:
            break
        dst.write(chunk)
        copied += len(chunk)
    return copied


# --------------------------------------------------------------------------- #
# Binary helpers
# --------------------------------------------------------------------------- #
def be32(buf: bytes, off: int) -> int:
    return struct.unpack_from(">I", buf, off)[0]


def be24(buf: bytes, off: int) -> int:
    return (buf[off] << 16) | (buf[off + 1] << 8) | buf[off + 2]


def read_cstr(buf: bytes, off: int) -> str:
    end = buf.find(b"\x00", off)
    if end < 0:
        end = len(buf)
    # GCRebuilder reads names with the default (latin-1-ish) encoding.
    return buf[off:end].decode("latin-1")


def human_size(n: int) -> str:
    units = ["B", "KB", "MB", "GB"]
    size = float(n)
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


# --------------------------------------------------------------------------- #
# Disc model
# --------------------------------------------------------------------------- #
@dataclass
class FstEntry:
    index: int          # FST record index (0 == root)
    is_dir: bool
    name: str
    offset: int         # file: data offset on disc; dir: 0
    size: int           # file: byte length; dir: 0
    parent: int = 0
    path: str = ""      # POSIX-style path within the disc, e.g. "a/b/file.bin"
    children: list = field(default_factory=list)


class DiscError(Exception):
    pass


class GameCubeImage:
    """Read/parse a GameCube image and support in-place file replacement."""

    def __init__(self, path: str):
        self.path = path
        self.size = os.path.getsize(path)
        self.entries: list[FstEntry] = []
        self.root: Optional[FstEntry] = None
        self._open_and_parse()

    # -- parsing ---------------------------------------------------------- #
    def _open_and_parse(self) -> None:
        if self.size < 0x0438:
            raise DiscError("Image is too short to be a GameCube disc.")
        with open(self.path, "rb") as f:
            header = f.read(BOOT_HEADER_SIZE)
            if be32(header, MAGIC_OFFSET) != GC_MAGIC:
                raise DiscError("Not a GameCube image (magic word missing).")

            self.game_code = read_cstr(header, 0x00)[:6]
            self.maker_code = header[0x04:0x06].decode("latin-1")
            self.disc_number = header[0x06]
            self.version = header[0x07]
            self.title = read_cstr(header, 0x20).strip()

            self.dol_offset = be32(header, 0x420)
            self.fst_offset = be32(header, 0x424)
            self.fst_size = be32(header, 0x428)
            self.max_fst_size = be32(header, 0x42C)
            self.user_position = be32(header, 0x430)
            self.user_length = be32(header, 0x434)

            if self.fst_offset <= 0 or self.fst_size <= 0:
                raise DiscError("Image has no file-system table (FST).")
            if self.fst_offset + self.fst_size > self.size:
                raise DiscError("Image is truncated (FST runs past end of file).")

            f.seek(self.fst_offset)
            fst = f.read(self.fst_size)

        self._parse_fst(fst)

    def _parse_fst(self, fst: bytes) -> None:
        if len(fst) < 12:
            raise DiscError("FST is too small.")
        total = be32(fst, 0x08)
        if total <= 0 or total * 12 > len(fst):
            raise DiscError("FST entry count is invalid.")
        string_table = total * 12

        entries: list[FstEntry] = []
        for i in range(total):
            off = i * 12
            flag = fst[off]
            name_off = be24(fst, off + 1)
            arg1 = be32(fst, off + 4)
            arg2 = be32(fst, off + 8)
            is_dir = flag == 1
            name = "" if i == 0 else read_cstr(fst, string_table + name_off)
            entries.append(
                FstEntry(
                    index=i,
                    is_dir=is_dir,
                    name=name,
                    offset=0 if is_dir else arg1,
                    size=0 if is_dir else arg2,
                )
            )

        # Walk the pre-order FST, tracking the directory stack so each entry
        # gets a parent and a full path. A directory's arg2 is the index of the
        # first entry that is no longer inside it.
        root = entries[0]
        root.path = ""
        stack = [(0, total)]  # (dir_index, end_index)
        for i in range(1, total):
            while len(stack) > 1 and i >= stack[-1][1]:
                stack.pop()
            parent_idx = stack[-1][0]
            e = entries[i]
            e.parent = parent_idx
            parent = entries[parent_idx]
            e.path = f"{parent.path}/{e.name}" if parent.path else e.name
            parent.children.append(i)
            if e.is_dir:
                end = be32(fst, i * 12 + 8)  # arg2 = index past last child
                if end <= i or end > total:
                    end = total
                stack.append((i, end))

        self.entries = entries
        self.root = root

    # -- file operations -------------------------------------------------- #
    def files(self) -> list[FstEntry]:
        return [e for e in self.entries if not e.is_dir]

    def slot_size(self, entry: FstEntry) -> int:
        """Bytes available for a file in place: distance to the next file on
        disc (GCRebuilder's Import constraint), or to end of image for the last.
        """
        nxt = min(
            (e.offset for e in self.files() if e.offset > entry.offset),
            default=self.size,
        )
        return nxt - entry.offset

    def extract(self, entry: FstEntry, out_path: str,
                progress: Optional[Callable[[int, int], None]] = None) -> None:
        if entry.is_dir:
            raise DiscError("Cannot extract a directory as a file.")
        with open(self.path, "rb") as src, open(out_path, "wb") as dst:
            src.seek(entry.offset)
            remaining = entry.size
            done = 0
            while remaining > 0:
                chunk = src.read(min(CHUNK, remaining))
                if not chunk:
                    break
                dst.write(chunk)
                remaining -= len(chunk)
                done += len(chunk)
                if progress:
                    progress(done, entry.size)

    def extract_dir(self, entry: FstEntry, out_root: str,
                    progress: Optional[Callable[[str], None]] = None) -> int:
        """Recursively extract a directory (or the whole root). Returns count."""
        base = out_root
        count = 0
        for idx in self._descendants(entry.index):
            e = self.entries[idx]
            rel = e.path if entry.index == 0 else e.path[len(entry.path) + 1:]
            target = os.path.join(base, *rel.split("/"))
            if e.is_dir:
                os.makedirs(target, exist_ok=True)
            else:
                os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
                self.extract(e, target)
                count += 1
                if progress:
                    progress(e.path)
        return count

    def _descendants(self, index: int):
        for child in self.entries[index].children:
            yield child
            if self.entries[child].is_dir:
                yield from self._descendants(child)

    def replace(self, entry: FstEntry, data: bytes) -> None:
        """Replace a file in place, matching GCRebuilder.Import semantics.

        The new data must fit in the file's on-disc slot. The FST size field is
        rewritten so the disc stays consistent; bytes freed by shrinking are
        zeroed so no stale content lingers in the old footprint.
        """
        if entry.is_dir:
            raise DiscError("Cannot replace a directory.")
        slot = self.slot_size(entry)
        if len(data) > slot:
            raise DiscError(
                f"File is too large for its slot: {human_size(len(data))} "
                f"> {human_size(slot)} available.\n"
                "In-place replacement cannot grow a file past the next file "
                "on disc (as in GCRebuilder)."
            )
        old_size = entry.size
        with open(self.path, "r+b") as f:
            f.seek(entry.offset)
            f.write(data)
            if old_size > len(data):
                f.write(b"\x00" * (old_size - len(data)))
            # Update the FST size field (offset +8 within the 12-byte record).
            f.seek(self.fst_offset + entry.index * 12 + 8)
            f.write(struct.pack(">I", len(data)))
        entry.size = len(data)

    # -- repack (full rebuild) -------------------------------------------- #
    def plan_repack(self, replacements: Optional[dict] = None) -> "RepackPlan":
        """Compute the new on-disc layout for a rebuild. `replacements` maps an
        FST index to a source: a file path, or the file's bytes in memory. Those
        files take their new size and every file is relaid out, so files may grow
        freely.

        Mirrors GCRebuilder's Rebuild/ReGenTOC: the system area (boot header,
        apploader, DOL, FST) is preserved verbatim, user files are placed in
        disc-address order from align(fst_end), each aligned to FILES_MOD.
        """
        replacements = replacements or {}
        data_start = align_up(self.fst_offset + self.fst_size)
        items: list[tuple[FstEntry, int, int, Optional[ReplacementSource]]] = []
        pos = data_start
        # addressRebuild: original on-disc order
        for e in sorted(self.files(), key=lambda e: e.offset):
            src = replacements.get(e.index)
            new_size = _src_size(src) if src is not None else e.size
            items.append((e, pos, new_size, src))
            pos = align_up(pos + new_size)
        return RepackPlan(data_start=data_start, items=items, total_len=pos)

    def repack(self, out_path: str, replacements: Optional[dict] = None,
               pad_to_disc: bool = False,
               progress: Optional[Callable[[str, int, int], None]] = None) -> "RepackPlan":
        plan = self.plan_repack(replacements)
        if plan.total_len > MAX_IMAGE_SIZE:
            raise DiscError(
                f"The resulting image is too large: "
                f"{human_size(plan.total_len)} > {human_size(MAX_IMAGE_SIZE)}.")
        if os.path.abspath(out_path) == os.path.abspath(self.path):
            raise DiscError("Repack destination must differ from the source image.")

        # Preserve the system area, then patch each file's FST offset/size.
        with open(self.path, "rb") as f:
            system = bytearray(f.read(plan.data_start))
        for entry, new_off, new_size, _ in plan.items:
            rec = self.fst_offset + entry.index * 12
            struct.pack_into(">I", system, rec + 4, new_off)
            struct.pack_into(">I", system, rec + 8, new_size)

        written = 0
        with open(self.path, "rb") as src_f, open(out_path, "wb") as out:
            out.write(system)
            written = len(system)
            for entry, new_off, new_size, src in plan.items:
                if written < new_off:
                    out.write(bytes(new_off - written))
                    written = new_off
                if src is not None:
                    with _open_src(src) as sf:
                        copied = _copy_stream(sf, out, new_size)
                else:
                    src_f.seek(entry.offset)
                    copied = _copy_stream(src_f, out, new_size)
                if copied < new_size:            # source shorter than expected
                    out.write(bytes(new_size - copied))
                written = new_off + new_size
                if progress:
                    progress(entry.path, written, plan.total_len)
            pad = align_up(written) - written
            if pad:
                out.write(bytes(pad))
                written += pad
            if pad_to_disc and written < MAX_IMAGE_SIZE:
                out.truncate(MAX_IMAGE_SIZE)
        return plan


@dataclass
class RepackPlan:
    data_start: int
    items: list           # (entry, new_offset, new_size, source_or_None)
    total_len: int


# --------------------------------------------------------------------------- #
# GUI
# --------------------------------------------------------------------------- #
def launch_gui() -> None:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    class App(tk.Tk):
        def __init__(self):
            super().__init__()
            self.title("gcrpy — GameCube ISO tool")
            self.geometry("860x600")
            self.minsize(640, 420)

            self.image: Optional[GameCubeImage] = None
            self.iid_to_entry: dict[str, FstEntry] = {}
            self.pending: dict[int, str] = {}   # fst_index -> replacement path
            self._busy = False

            self._build_menu()
            self._build_toolbar()
            self._build_body()
            self._build_statusbar()
            self._update_actions()

        # -- layout ------------------------------------------------------- #
        def _build_menu(self):
            menubar = tk.Menu(self)
            filem = tk.Menu(menubar, tearoff=0)
            filem.add_command(label="Open ISO…", accelerator="Ctrl+O",
                              command=self.open_iso)
            filem.add_command(label="Close", command=self.close_iso)
            filem.add_separator()
            filem.add_command(label="Quit", command=self.destroy)
            menubar.add_cascade(label="File", menu=filem)
            self.config(menu=menubar)
            self.bind("<Control-o>", lambda e: self.open_iso())

        def _build_toolbar(self):
            bar = ttk.Frame(self, padding=(6, 6))
            bar.pack(side="top", fill="x")
            self.btn_open = ttk.Button(bar, text="Open ISO…", command=self.open_iso)
            self.btn_extract = ttk.Button(bar, text="Extract…", command=self.extract_selected)
            self.btn_extract_all = ttk.Button(bar, text="Extract All…", command=self.extract_all)
            self.btn_replace = ttk.Button(bar, text="Replace…", command=self.stage_replace)
            self.btn_repack = ttk.Button(bar, text="Repack As…", command=self.repack_as)
            for b in (self.btn_open, self.btn_extract, self.btn_extract_all,
                      self.btn_replace, self.btn_repack):
                b.pack(side="left", padx=(0, 6))

        def _build_body(self):
            paned = ttk.PanedWindow(self, orient="horizontal")
            paned.pack(side="top", fill="both", expand=True, padx=6)

            # tree
            left = ttk.Frame(paned)
            cols = ("size", "offset")
            self.tree = ttk.Treeview(left, columns=cols, selectmode="browse")
            self.tree.heading("#0", text="Name")
            self.tree.heading("size", text="Size")
            self.tree.heading("offset", text="Offset")
            self.tree.column("#0", width=360, anchor="w")
            self.tree.column("size", width=90, anchor="e")
            self.tree.column("offset", width=110, anchor="e")
            vsb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=vsb.set)
            self.tree.tag_configure("staged", foreground="#1a7f37")
            self.tree.pack(side="left", fill="both", expand=True)
            vsb.pack(side="right", fill="y")
            self.tree.bind("<<TreeviewSelect>>", lambda e: self._update_actions())
            self.tree.bind("<Double-1>", lambda e: self.extract_selected())
            self.tree.bind("<Button-3>", self._popup_menu)
            self.tree.bind("<Button-2>", self._popup_menu)  # macOS right-click
            self.tree.bind("<Control-Button-1>", self._popup_menu)

            self.ctx = tk.Menu(self, tearoff=0)
            self.ctx.add_command(label="Extract…", command=self.extract_selected)
            self.ctx.add_command(label="Replace (stage for repack)…",
                                 command=self.stage_replace)
            self.ctx.add_command(label="Replace in place (if it fits)…",
                                 command=self.replace_in_place)
            self.ctx.add_command(label="Unstage replacement",
                                 command=self.unstage_replace)
            paned.add(left, weight=3)

            # info panel
            right = ttk.Frame(paned, padding=6)
            ttk.Label(right, text="Disc info", font=("", 11, "bold")).pack(anchor="w")
            self.info = tk.Text(right, width=34, height=20, wrap="word",
                                relief="flat", state="disabled")
            self.info.pack(fill="both", expand=True, pady=(4, 0))
            paned.add(right, weight=1)

        def _build_statusbar(self):
            self.status = tk.StringVar(value="No image loaded.")
            bar = ttk.Frame(self, relief="sunken")
            bar.pack(side="bottom", fill="x")
            ttk.Label(bar, textvariable=self.status, anchor="w",
                      padding=(6, 2)).pack(side="left", fill="x", expand=True)
            self.progress = ttk.Progressbar(bar, mode="determinate", length=160)
            self.progress.pack(side="right", padx=6, pady=2)

        # -- actions ------------------------------------------------------ #
        def open_iso(self):
            if self._busy:
                return
            path = filedialog.askopenfilename(
                title="Open GameCube image",
                filetypes=[("GameCube images", "*.iso *.gcm"), ("All files", "*.*")],
            )
            if not path:
                return
            try:
                img = GameCubeImage(path)
            except (DiscError, OSError, struct.error) as exc:
                messagebox.showerror("Cannot open image", str(exc))
                return
            self.image = img
            self.pending.clear()
            self._populate_tree()
            self._show_info()
            self.status.set(
                f"{os.path.basename(path)} — {len(img.files())} files, "
                f"{human_size(img.size)}"
            )
            self._update_actions()

        def close_iso(self):
            self.image = None
            self.iid_to_entry.clear()
            self.pending.clear()
            self.tree.delete(*self.tree.get_children())
            self._set_info_text("")
            self.status.set("No image loaded.")
            self._update_actions()

        def _populate_tree(self):
            self.tree.delete(*self.tree.get_children())
            self.iid_to_entry.clear()
            assert self.image

            def insert(entry: FstEntry, parent_iid: str):
                iid = str(entry.index)
                if entry.index == 0:
                    text = f"root ({self.image.game_code})"
                    self.tree.insert(parent_iid, "end", iid=iid, text=text,
                                     values=("", ""), open=True)
                else:
                    if entry.is_dir:
                        vals = ("", "")
                    else:
                        vals = (human_size(entry.size), f"0x{entry.offset:08X}")
                    self.tree.insert(parent_iid, "end", iid=iid, text=entry.name,
                                     values=vals)
                self.iid_to_entry[iid] = entry
                # directories first, then files, each name-sorted
                kids = sorted(
                    (self.image.entries[c] for c in entry.children),
                    key=lambda e: (not e.is_dir, e.name.lower()),
                )
                for child in kids:
                    insert(child, iid)

            insert(self.image.root, "")

        def _selected_entry(self) -> Optional[FstEntry]:
            sel = self.tree.selection()
            return self.iid_to_entry.get(sel[0]) if sel else None

        def extract_selected(self):
            if self._busy:
                return
            entry = self._selected_entry()
            if not entry or not self.image:
                return
            if entry.is_dir:
                self._extract_dir(entry)
                return
            out = filedialog.asksaveasfilename(
                title="Export file", initialfile=entry.name)
            if not out:
                return

            def work():
                self.image.extract(entry, out, progress=self._progress_cb)
            self._run_async(f"Exporting {entry.name}…", work,
                            done_msg=f"Exported {entry.name}")

        def extract_all(self):
            if not self.image:
                return
            self._extract_dir(self.image.root)

        def _extract_dir(self, entry: FstEntry):
            if self._busy or not self.image:
                return
            dest = filedialog.askdirectory(title="Export to folder")
            if not dest:
                return
            name = "root" if entry.index == 0 else entry.name
            out_root = os.path.join(dest, name)

            def work():
                self.image.extract_dir(
                    entry, out_root,
                    progress=lambda p: self._set_status(f"Exporting {p}…"))
            self._run_async(f"Exporting {name}…", work,
                            done_msg=f"Exported to {out_root}",
                            indeterminate=True)

        def _popup_menu(self, event):
            iid = self.tree.identify_row(event.y)
            if iid:
                self.tree.selection_set(iid)
            entry = self._selected_entry()
            if self._busy or not entry:
                return
            is_file = not entry.is_dir
            self.ctx.entryconfig("Extract…", state="normal")
            self.ctx.entryconfig("Replace (stage for repack)…",
                                 state="normal" if is_file else "disabled")
            self.ctx.entryconfig("Replace in place (if it fits)…",
                                 state="normal" if is_file else "disabled")
            self.ctx.entryconfig(
                "Unstage replacement",
                state="normal" if (is_file and entry.index in self.pending)
                else "disabled")
            self.ctx.tk_popup(event.x_root, event.y_root)

        def _row_size_text(self, entry) -> str:
            if entry.index in self.pending:
                try:
                    return f"● {human_size(os.path.getsize(self.pending[entry.index]))}"
                except OSError:
                    return "● ?"
            return human_size(entry.size)

        def stage_replace(self):
            if self._busy or not self.image:
                return
            entry = self._selected_entry()
            if not entry or entry.is_dir:
                return
            src = filedialog.askopenfilename(title=f"Replace {entry.name} with…")
            if not src:
                return
            self.pending[entry.index] = src
            self.tree.set(str(entry.index), "size", self._row_size_text(entry))
            self.tree.item(str(entry.index), tags=("staged",))
            self._show_info()
            self._set_status(
                f"Staged {entry.name} ({len(self.pending)} edit(s)); "
                f"use Repack As… to write a new ISO.")
            self._update_actions()

        def unstage_replace(self):
            entry = self._selected_entry()
            if not entry or entry.index not in self.pending:
                return
            del self.pending[entry.index]
            self.tree.set(str(entry.index), "size", self._row_size_text(entry))
            self.tree.item(str(entry.index), tags=())
            self._show_info()
            self._set_status(f"Unstaged {entry.name}")
            self._update_actions()

        def replace_in_place(self):
            if self._busy or not self.image:
                return
            entry = self._selected_entry()
            if not entry or entry.is_dir:
                return
            src = filedialog.askopenfilename(
                title=f"Replace {entry.name} in place with…")
            if not src:
                return
            try:
                data = open(src, "rb").read()
            except OSError as exc:
                messagebox.showerror("Cannot read file", str(exc))
                return
            slot = self.image.slot_size(entry)
            if len(data) > slot:
                messagebox.showerror(
                    "File too large",
                    f"{os.path.basename(src)} is {human_size(len(data))}, but "
                    f"only {human_size(slot)} is available in place.\n\n"
                    "Use 'Replace…' to stage it and 'Repack As…' to write a new "
                    "image where files can grow.")
                return
            if not messagebox.askyesno(
                "Replace in place",
                f"Overwrite '{entry.path}'\n"
                f"({human_size(entry.size)} → {human_size(len(data))}) "
                f"inside the current image on disk?\n\nThis modifies the ISO "
                "immediately."):
                return
            try:
                self.image.replace(entry, data)
            except (DiscError, OSError) as exc:
                messagebox.showerror("Replace failed", str(exc))
                return
            self.tree.set(str(entry.index), "size", self._row_size_text(entry))
            self._set_status(f"Replaced {entry.name} in place")
            messagebox.showinfo("Done", f"Replaced '{entry.name}' in place.")

        def repack_as(self):
            if self._busy or not self.image:
                return
            out = filedialog.asksaveasfilename(
                title="Repack to new image", defaultextension=".iso",
                filetypes=[("GameCube image", "*.iso *.gcm"), ("All files", "*.*")])
            if not out:
                return
            if os.path.abspath(out) == os.path.abspath(self.image.path):
                messagebox.showerror(
                    "Invalid destination",
                    "Choose a different file than the source image.")
                return
            pad = messagebox.askyesno(
                "Disc size",
                "Pad the output to the full disc size (1.4 GB)?\n\n"
                "Yes — maximum-compatibility image (matches GCRebuilder).\n"
                "No — smaller trimmed image (works in Dolphin and most tools).")
            replacements = dict(self.pending)
            img = self.image

            def work():
                img.repack(out, replacements=replacements, pad_to_disc=pad,
                           progress=lambda p, done, total:
                               self._progress_cb(done, total))

            def done():
                if messagebox.askyesno(
                    "Repack complete",
                    f"Wrote {os.path.basename(out)}.\n\nOpen it now?"):
                    try:
                        new = GameCubeImage(out)
                    except (DiscError, OSError) as exc:
                        messagebox.showerror("Cannot open image", str(exc))
                        return
                    self.image = new
                    self.pending.clear()
                    self._populate_tree()
                    self._show_info()
                    self.status.set(
                        f"{os.path.basename(out)} — {len(new.files())} files, "
                        f"{human_size(new.size)}")
                    self._update_actions()

            self._run_async(f"Repacking → {os.path.basename(out)}…", work,
                            done_msg=f"Repacked to {out}", on_success=done)

        # -- info panel --------------------------------------------------- #
        def _show_info(self):
            img = self.image
            if not img:
                self._set_info_text("")
                return
            lines = [
                f"Title:     {img.title}",
                f"Game ID:   {img.game_code}",
                f"Maker:     {img.maker_code}",
                f"Disc #:    {img.disc_number}",
                f"Version:   {img.version}",
                "",
                f"Image size:  {human_size(img.size)}",
                f"DOL offset:  0x{img.dol_offset:08X}",
                f"FST offset:  0x{img.fst_offset:08X}",
                f"FST size:    {human_size(img.fst_size)}",
                f"Max FST:     {human_size(img.max_fst_size)}",
                "",
                f"Entries:     {len(img.entries)}",
                f"Files:       {len(img.files())}",
                f"Dirs:        {sum(1 for e in img.entries if e.is_dir)}",
            ]
            if self.pending:
                lines += ["", f"Staged edits: {len(self.pending)}"]
            self._set_info_text("\n".join(lines))

        def _set_info_text(self, text: str):
            self.info.configure(state="normal")
            self.info.delete("1.0", "end")
            self.info.insert("1.0", text)
            self.info.configure(state="disabled")

        # -- async plumbing ----------------------------------------------- #
        def _run_async(self, busy_msg, work, done_msg="Done",
                       indeterminate=False, on_success=None):
            self._busy = True
            self._update_actions()
            self._set_status(busy_msg)
            if indeterminate:
                self.progress.configure(mode="indeterminate")
                self.progress.start(12)
            else:
                self.progress.configure(mode="determinate", value=0)

            def runner():
                error = None
                try:
                    work()
                except Exception as exc:  # surfaced to the user below
                    error = exc
                self.after(0, lambda: finish(error))

            def finish(error):
                self._busy = False
                self.progress.stop()
                self.progress.configure(value=0)
                self._update_actions()
                if error:
                    messagebox.showerror("Operation failed", str(error))
                    self._set_status("Ready")
                else:
                    self._set_status(done_msg)
                    if on_success:
                        on_success()

            threading.Thread(target=runner, daemon=True).start()

        def _progress_cb(self, done, total):
            if total <= 0:
                return
            self.after(0, lambda: self.progress.configure(
                value=done * 100 / total, maximum=100))

        def _set_status(self, text):
            self.after(0, lambda: self.status.set(text))

        def _update_actions(self):
            has_img = self.image is not None
            entry = self._selected_entry()
            is_file = bool(entry and not entry.is_dir)
            state = "disabled" if self._busy else "normal"
            self.btn_open.configure(state=state)
            self.btn_extract.configure(
                state=state if (has_img and entry) else "disabled")
            self.btn_extract_all.configure(
                state=state if has_img else "disabled")
            self.btn_replace.configure(
                state=state if is_file else "disabled")
            self.btn_repack.configure(
                state=state if has_img else "disabled")

    App().mainloop()


if __name__ == "__main__":
    launch_gui()
