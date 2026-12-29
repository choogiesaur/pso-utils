#!/usr/bin/env python3
"""Build a PSO Ep1&2 (GPOE8P) download-quest memory-card save from a quest's .bin and .dat, or .qst.

usage:
  python import_quest.py --bin QUEST.bin --dat QUEST.dat SERIAL OUTPUT [options]
  python import_quest.py --qst QUEST.qst SERIAL OUTPUT [options]

INPUT (one of):
  --bin FILE --dat FILE   the quest's two files (the usual form; PRS-compressed or raw)
  --qst FILE              a GameCube quest .qst that bundles the .bin and .dat (online or download)

SERIAL (the quest is encrypted with the player's serial, so each card only loads its own quests):
  --serial NUMBER         the player's serial number in decimal, as the game shows it (Hunter's License)
  --offline               serial 0, for a character with no online serial set
  --serial-from FILE      read it from a file, either:
                            a card image (.raw) - the system and character files are found within;
                            a character save (PSO_CHARACTER .gci) - also give the system seed with
                              --system SYSTEM.gci (or --serial-seed HEX).
                          The serial lives in the character save (the system file only holds the
                          seed that decrypts it), so a system .gci on its own is not enough.  The
                          character save's CRC is checked, so a wrong seed is reported rather than
                          giving a bad serial.
  --system FILE           a system .gci (or .raw), to supply the seed for a character .gci

OUTPUT (at least one):
  --gci-dir DIR           write the two .gci files (the .bin and .dat halves) into DIR
  --card CARD.raw         add the quest to a memory card image (resize_card.py first if it is full)

other:
  --index N               the even card-file index for the pair (.bin=N, .dat=N+1); default: the
                          first free pair from 4, or 4 for --gci-dir
  --title TEXT            the name shown in the GameCube card manager; default: the quest's own name
  --template REF.gci      copy the banner and icon pictures from an existing quest .gci; without it a
                          plain placeholder banner and icon are generated (the game does not care)
  --banner IMAGE          a picture for the banner (scaled to 96x32, so 3:1 pictures fit best);
                          overrides --template's banner. Needs Pillow (pip install pillow)
  --icon IMAGE            a picture for the icon (scaled to 32x32); overrides --template's icon.
                          Without either, a down-arrow icon is drawn
  --language NAME         japanese, english (default), german, french or spanish: the quest header is
                          set to this so the game lists it (it only lists quests in its own language)

The on-card format and the ciphers are from zeroz41/pso-decomp; see the download-quest-format note.
A quest is two card files: the even index holds the .bin (the script, with the quest header), the odd
holds the .dat (the map and enemy layout). Inputs may be PRS-compressed (the usual form) or raw; the
tool detects which and compresses raw input. This builds a valid, correctly encrypted save, but only a
real load on the console or PC can confirm a given quest and serial are accepted."""
import argparse
import os
import random
import struct
import subprocess
import sys

BLOCK = 0x2000
CARD_HEADER = 0x2048            # sizeof(CardSaveHeader)
BANNER = 96 * 32 * 2           # RGB5A3 96x32
ICON = 32 * 32 * 2             # RGB5A3 32x32
LANGUAGES = {"japanese": 0, "english": 1, "german": 2, "french": 3, "spanish": 4}   # QuestBinHeader.language
# The two character-file layouts in pso-decomp, by card file name: (file size, serial_number offset,
# cipher_seed offset). PSO_CHARACTER (CharacterFile) is the one the game's load/save path uses
# (pso_character_card_filename; decrypt_char_data / encrypt_save_data). PSO3_CHARACTER
# (Pso3CharacterFile; decrypt_character_save) is the other. Both use the same three-layer cipher.
CHAR_LAYOUTS = {
    b"PSO_CHARACTER": (0x1156C, 0x1152C, 0x11568),
    b"PSO3_CHARACTER": (0x194B0, 0x193E0, 0x194AC),
}
QUEST_FIRST_INDEX = 4
QUEST_INDEX_LIMIT = 95
M = 0xFFFFFFFF


# ---------------------------------------------------------------- SubtractiveRng (src/pso/system/SubtractiveRng.cpp)
def _s32(x):
    x &= M
    return x - 0x100000000 if x & 0x80000000 else x


class Rng:
    def __init__(self, seed=0):
        self.table = [0] * 56
        self.set_seed(seed)

    def set_seed(self, seed):
        seed = _s32(seed)
        t = self.table
        t[55] = seed
        prev = 1
        for i in range(1, 55):
            idx = (21 * i) % 55
            t[idx] = prev
            prev = _s32(seed - prev)
            seed = t[idx]
        for _ in range(4):
            self.refill()
        self.pos = 55

    def refill(self):
        t = self.table
        for i in range(1, 25):
            t[i] = _s32(t[i] - t[i + 31])
        for i in range(25, 56):
            t[i] = _s32(t[i] - t[i - 24])

    def next(self):
        last = self.pos
        self.pos = last + 1
        if last + 1 > 55:
            self.refill()
            self.pos = 1
        return self.table[self.pos] & M

    def range(self, x):
        return ((x * (self.next() >> 16)) >> 16) & 0xFFFF

    def make_shuffle(self):
        perm = list(range(256))
        unperm = [0] * 256
        for i in range(255, -1, -1):
            idx = self.range(i + 1)
            v = perm[idx]
            perm[idx] = perm[i]
            unperm[v] = i
            perm[i] = v
        return perm, unperm


def _words(buf, little):
    n = len(buf) // 4
    return list(struct.unpack(("<" if little else ">") + "%dI" % n, buf[:n * 4])), n


def apply_rng_cipher(buf, seed):      # data[i] = next() - data[i]  (big-endian words; self-inverse)
    r = Rng(seed)
    ws, n = _words(buf, False)
    for i in range(n):
        ws[i] = (r.next() - ws[i]) & M
    out = bytearray(buf)
    out[:n * 4] = struct.pack(">%dI" % n, *ws)
    return bytes(out)


def xor_buffer(buf, seed):            # data[i] ^= next()  (big-endian words)
    r = Rng(seed)
    ws, n = _words(buf, False)
    for i in range(n):
        ws[i] ^= r.next()
    out = bytearray(buf)
    out[:n * 4] = struct.pack(">%dI" % n, *ws)
    return bytes(out)


def crypt_data_be(buf, seed):         # data[i] ^= next()  (little-endian words; the inner PRS cipher)
    r = Rng(seed)
    ws, n = _words(buf, True)
    for i in range(n):
        ws[i] ^= r.next()
    out = bytearray(buf)
    out[:n * 4] = struct.pack("<%dI" % n, *ws)
    return bytes(out)


def shuffle(buf, seed, inverse):
    r = Rng(seed)
    perm, unperm = r.make_shuffle()
    p = unperm if inverse else perm
    out = bytearray(buf)
    for blk in range(len(buf) >> 8):
        base = blk << 8
        for i in range(256):
            out[base + p[i]] = buf[base + i]
    return bytes(out)


# ---------------------------------------------------------------- CRC32 (calc_crc32_bitwise / calc_download_crc32)
def crc32(data):
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xEDB88320 if crc & 1 else crc >> 1
    return crc ^ 0xFFFFFFFF


# ---------------------------------------------------------------- PRS (src/pso/system/prs.cpp)
class _PrsW:
    def __init__(self):
        self.out = bytearray()
        self.nb = 0
        self.ci = 0

    def bit(self, b):
        if self.nb % 8 == 0:
            self.ci = len(self.out)
            self.out.append(0)
        if b:
            self.out[self.ci] |= 1 << (self.nb % 8)
        self.nb += 1

    def byte(self, b):
        self.out.append(b)


def prs_compress(data):
    """an all-literal PRS stream: correct, a little larger than data (the decoder accepts it)"""
    w = _PrsW()
    for b in data:
        w.bit(1)
        w.byte(b)
    w.bit(0)
    w.bit(1)
    w.byte(0)
    w.byte(0)
    return bytes(w.out)


def prs_decompress(src):
    return _prs(src)[0]


def _prs(src):
    out = bytearray()
    si = [0]
    ctrl = [0]
    bits = [0]

    def rb():
        b = src[si[0]]
        si[0] += 1
        return b

    def cbit():
        if bits[0] == 0:
            ctrl[0] = rb()
            bits[0] = 8
        bit = ctrl[0] & 1
        ctrl[0] >>= 1
        bits[0] -= 1
        return bit

    while True:
        while cbit():
            out.append(rb())
        if cbit():
            size = rb()
            hi = rb()
            if (hi | size) == 0:
                break
            off = (hi << 5) + (size >> 3) - 0x2000
            size &= 7
            size = size + 2 if size else rb() + 1
        else:
            a = cbit()
            b = cbit()
            size = (a << 1) + b + 2
            off = rb() - 256
        start = len(out) + off
        for _ in range(size):
            out.append(out[start] if 0 <= start < len(out) else 0)
            start += 1
    return bytes(out), si[0]


def _prs_is_clean(data):
    """decompress `data` and return the output if the stream ends exactly at the input's end
    (trailing zero padding allowed); else None. A format check, independent of the ratio."""
    try:
        out, consumed = _prs(data)
    except Exception:
        return None
    if consumed > len(data) or any(data[consumed:]):
        return None
    return out


def sniff_compressed(data, is_bin):
    """is `data` already PRS-compressed? It must decompress cleanly (the stream ends at the input's
    end); a .bin must also decompress to a plausible QuestBinHeader. Use --bin-raw/--bin-compressed
    (etc.) to override when a guess is wrong."""
    out = _prs_is_clean(data)
    if out is None or len(out) == 0:
        return False
    if is_bin:
        if len(out) < 0x34:
            return False
        code_off, func_off = struct.unpack(">II", out[0:8])
        if not (0 < code_off <= len(out) and 0 < func_off <= len(out)):
            return False
        if out[0x13] not in (0, 1, 2):        # episode
            return False
        name = out[0x14:0x34].split(b"\0")[0]
        if not name:
            return False
        try:
            name.decode("ascii")
        except UnicodeDecodeError:
            return False
        return True
    return True


def _is_compressed(data, force, is_bin):
    return sniff_compressed(data, is_bin) if force is None else (force == "compressed")


# ---------------------------------------------------------------- serial resolution
def extract_serial_from_character(char_payload, serial_seed, name=b"PSO_CHARACTER"):
    """decrypt a character file of the layout for card file `name` (unshuffle, apply_rng_cipher with the
    system seed, then xor_buffer with the file's own cipher_seed) and read its serial_number.
    returns (serial_access, serial_string), or exits if the file's CRC does not match."""
    CHAR_FILE, CHAR_SERIAL_OFF, CHAR_CIPHER_SEED_OFF = CHAR_LAYOUTS[name]
    if len(char_payload) < CHAR_FILE:
        sys.exit("the %s save is %d bytes, shorter than its layout (0x%X)"
                 % (name.decode(), len(char_payload), CHAR_FILE))
    data = char_payload[:CHAR_FILE]
    data = shuffle(data, serial_seed, inverse=True)
    data = apply_rng_cipher(data, serial_seed)
    cipher_seed = struct.unpack(">i", data[CHAR_CIPHER_SEED_OFF:CHAR_CIPHER_SEED_OFF + 4])[0]
    data = bytearray(data)
    data[:CHAR_CIPHER_SEED_OFF] = xor_buffer(bytes(data[:CHAR_CIPHER_SEED_OFF]), cipher_seed)
    stored = struct.unpack(">I", data[0:4])[0]
    chk = bytearray(data)
    chk[0:4] = b"\0\0\0\0"
    if crc32(bytes(chk)) != stored:
        sys.exit("the character save did not decrypt (CRC mismatch): the system seed is wrong, or this "
                 "is not a GPOE8P character file")
    s = bytes(data[CHAR_SERIAL_OFF:CHAR_SERIAL_OFF + 16]).split(b"\0")[0]
    try:
        text = s.decode("ascii")
    except UnicodeDecodeError:
        sys.exit("the character save decrypted but its serial number is not text")
    value = 0
    try:
        value = int(text, 16) & M if text else 0
    except ValueError:
        sys.exit("the character save's serial number %r is not a hex value" % text)
    return value, text


def walk_card_files(card):
    """yield (name, payload_bytes) for each file on a memory card image (directory + BAT, newest copy)"""
    if len(card) < 5 * BLOCK or len(card) % BLOCK:
        sys.exit("the card image is %d bytes, not a memory card" % len(card))
    nblocks = len(card) // BLOCK

    def pick(a, b, sum_off, sum_len, ctr_off, sum_at):
        best = None
        for blk in (a, b):
            d = card[blk * BLOCK:(blk + 1) * BLOCK]
            ok = _cardsum(d[sum_off:sum_off + sum_len]) == d[sum_at:sum_at + 4]
            ctr = struct.unpack(">H", d[ctr_off:ctr_off + 2])[0]
            ctr = ctr - 0x10000 if ctr & 0x8000 else ctr
            if ok and (best is None or ctr > best[1]):
                best = (d, ctr)
        if best is None:
            sys.exit("the card's directory or allocation table is damaged")
        return best[0]

    dirb = pick(1, 2, 0, 0x1FFC, 0x1FFA, 0x1FFC)
    bat = pick(3, 4, 4, 0x1FFC, 4, 0)
    for n in range(127):
        e = dirb[n * 0x40:(n + 1) * 0x40]
        if e[0:4] == b"\xff\xff\xff\xff":
            continue
        name = bytes(e[8:0x28]).split(b"\0")[0]
        first = struct.unpack(">H", e[0x36:0x38])[0]
        count = struct.unpack(">H", e[0x38:0x3A])[0]
        data = bytearray()
        blk = first
        for _ in range(count):
            data += card[blk * BLOCK:(blk + 1) * BLOCK]
            blk = struct.unpack(">H", bat[0x0A + (blk - 5) * 2:0x0C + (blk - 5) * 2])[0]
            if blk == 0xFFFF or blk == 0:
                break
        yield name, bytes(data)


def _cardsum(data):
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


def system_serial_seed(system_payload):
    # SystemSaveData.serial_seed at 0x118 (the payload after the CardSaveHeader)
    if len(system_payload) < 0x11C:
        sys.exit("the system save is too short")
    return struct.unpack(">i", system_payload[0x118:0x11C])[0]


def gci_name_and_payload(blob):
    """a .gci's internal file name and its save payload (after the 0x40 entry and CardSaveHeader)"""
    name = bytes(blob[8:0x28]).split(b"\0")[0]
    return name, blob[0x40 + CARD_HEADER:]


def gather_serial_sources(paths, seed):
    """from any mix of card .raw images, system .gci and character .gci, collect the system serial
    seed and the (encrypted) character payload. The authoritative download serial lives in the
    character save; the system file only holds the seed that decrypts it."""
    char_payload, char_name = None, None
    for path in paths:
        blob = open(path, "rb").read()
        if blob[0:4] == b"GPOE":                       # a .gci save
            name, payload = gci_name_and_payload(blob)
            if name == b"PSO_SYSTEM":
                seed = system_serial_seed(payload) if seed is None else seed
            elif name in CHAR_LAYOUTS:
                char_payload, char_name = payload, name
            else:
                sys.exit("%s is a %s save; give a system (PSO_SYSTEM) or character (PSO_CHARACTER) .gci, "
                         "or a card .raw" % (path, name.decode("ascii", "replace")))
        elif len(blob) >= 5 * BLOCK and len(blob) % BLOCK == 0:   # a memory card image
            files = dict(walk_card_files(blob))
            if seed is None and b"PSO_SYSTEM" in files:
                seed = system_serial_seed(files[b"PSO_SYSTEM"][CARD_HEADER:])
            for cname in CHAR_LAYOUTS:             # PSO_CHARACTER first: the game's own file
                if cname in files:
                    char_payload, char_name = files[cname][CARD_HEADER:], cname
                    break
        else:
            sys.exit("%s is neither a .gci save nor a memory card image" % path)
    return seed, char_payload, char_name


def resolve_serial(args):
    if args.offline:
        return 0, "0"
    if args.serial is not None:
        text = args.serial.strip()
        try:
            value = int(text, 10) & M       # the decimal serial as read off the Hunter's License
        except ValueError:
            sys.exit("--serial %r is not a decimal number (enter the serial as the game shows it)" % args.serial)
        return value, text

    paths = [p for p in (args.serial_from, args.system) if p]
    if not paths and args.serial_seed is None:
        sys.exit("give a serial: --serial NUMBER, --offline, or --serial-from a card .raw / system / character .gci")
    seed, char_payload, char_name = gather_serial_sources(paths, args.serial_seed)

    if char_payload is not None:
        if seed is None:
            sys.exit("a character save needs the system seed: also pass the card .raw or the system .gci "
                     "(--system), or --serial-seed HEX")
        value, text = extract_serial_from_character(char_payload, seed, char_name)
        print("  serial read from the character save (%s)" % char_name.decode())
        if (seed & M) != value:
            print("  (the system seed is %u / 0x%08x; the character's own serial is used)" % (seed & M, seed & M))
        return value, text

    # Only a system file (or seed) was given. The download serial is the online serial in the
    # character save, which a system file does not hold, so this is not enough on its own.
    sys.exit("a system file only holds the seed that decrypts the character save, not the serial "
             "itself. Pass your card .raw or your character .gci (with the system file for its seed), "
             "or give the serial directly with --serial NUMBER.")


# ---------------------------------------------------------------- build the save
def build_inner(component, force=None, is_bin=False):
    """the QuestDownloadFile bytes: [decompressed_size LE][seed LE][PRS data, crypted with seed]"""
    compressed = _is_compressed(component, force, is_bin)
    if compressed:
        prs = component
        dec_size = len(prs_decompress(component))
    else:
        prs = prs_compress(component)
        dec_size = len(component)
    seed = random.getrandbits(32)
    enc = crypt_data_be(prs.ljust((len(prs) + 3) // 4 * 4, b"\0"), seed)
    return struct.pack("<I", dec_size) + struct.pack("<I", seed) + enc


def build_payload(inner, serial):
    """encrypt_download_data: [s0][crc32][inner] shuffled and ciphered with the serial"""
    s0 = random.getrandbits(32)
    payload = bytearray(struct.pack(">I", s0) + b"\0\0\0\0" + inner)
    if len(payload) % 4:
        payload += b"\0" * (4 - len(payload) % 4)
    size = len(payload)
    payload[4:8] = struct.pack(">I", crc32(bytes(payload)))
    payload = payload[:4] + bytearray(xor_buffer(bytes(payload[4:]), s0))
    payload = apply_rng_cipher(bytes(payload), serial)
    payload = shuffle(payload, serial, inverse=False)
    return bytes(payload), size


def encode_rgb5a3(pixel, w, h):
    """encode pixel(x, y) -> (r, g, b, a) as GameCube RGB5A3 in the console's 4x4 tile order (what the
    card manager and the game read). Opaque pixels use the 5:5:5 form (top bit set); translucent ones
    the 3:4:4:4 form."""
    out = bytearray()
    for ty in range(0, h, 4):
        for tx in range(0, w, 4):
            for y in range(ty, ty + 4):
                for x in range(tx, tx + 4):
                    r, g, b, a = pixel(x, y)
                    if a >= 0xE0:
                        v = 0x8000 | (r >> 3) << 10 | (g >> 3) << 5 | (b >> 3)
                    else:
                        v = (a >> 5) << 12 | (r >> 4) << 8 | (g >> 4) << 4 | (b >> 4)
                    out += struct.pack(">H", v)
    return bytes(out)


def placeholder_banner_icon():
    """drawn here, no game data: a blue gradient banner and a down-arrow ("download") icon"""
    def banner(x, y):
        return (0x10 + x, 0x30 + y * 2, 0x90 + y * 3, 0xFF)

    def icon(x, y):
        cx = x - 15.5
        if not (2 <= x <= 29 and 2 <= y <= 29):
            return (0, 0, 0, 0)                                  # transparent margin
        shaft = abs(cx) <= 4 and 5 <= y <= 17
        head = 15 <= y <= 26 and abs(cx) <= 26 - y - 0.5 + 1     # triangle pointing down
        if shaft or head:
            return (0xF0, 0xF8, 0xFF, 0xFF)
        return (0x20, 0x50 + y * 3, 0xB0, 0xFF)
    return encode_rgb5a3(banner, 96, 32), encode_rgb5a3(icon, 32, 32)


def image_to_rgb5a3(path, w, h):
    """load a picture (PNG, JPEG, ...), scale it to w x h and encode it as GameCube RGB5A3 in the
    console's 4x4 tile order (what the card manager and the game read). Opaque pixels use the 5:5:5
    form (top bit set); translucent ones the 3:4:4:4 form. Needs Pillow (pip install pillow)."""
    try:
        from PIL import Image
    except ImportError:
        sys.exit("--banner/--icon need Pillow: pip install pillow")
    img = Image.open(path).convert("RGBA")
    if abs(img.width / img.height - w / h) > 0.02:
        print("  note: %s is %dx%d, not %d:%d; it is stretched to fit" % (path, img.width, img.height, w, h))
    img = img.resize((w, h), Image.LANCZOS)
    pix = img.load()
    return encode_rgb5a3(lambda x, y: pix[x, y], w, h)


def build_card_file(payload, size, title, comment, banner, icon):
    h = bytearray(CARD_HEADER)
    h[0:32] = title.encode("ascii", "replace")[:32].ljust(32, b"\0")
    h[32:64] = comment.encode("ascii", "replace")[:32].ljust(32, b"\0")
    h[0x40:0x40 + BANNER] = banner[:BANNER].ljust(BANNER, b"\0")
    h[0x1840:0x1840 + ICON] = icon[:ICON].ljust(ICON, b"\0")
    h[0x2040:0x2044] = struct.pack(">i", size)
    h[0x2044:0x2048] = b"\0\0\0\0"
    h[0x2044:0x2048] = struct.pack(">I", crc32(bytes(h)))
    blocks = (size + CARD_HEADER + BLOCK - 1) // BLOCK
    data = bytes(h) + payload
    data = data.ljust(blocks * BLOCK, b"\0")
    return data, blocks


def build_gci(name, data, blocks, template):
    ent = bytearray(b"\xff" * 0x40)
    ent[0:4] = b"GPOE"
    ent[4:6] = b"8P"
    ent[7] = 2                                   # banner format: RGB5A3
    ent[8:0x28] = name.encode().ljust(0x20, b"\0")
    ent[0x28:0x2C] = struct.pack(">I", 0)        # modification time (seconds since 2000); 0 is fine
    ent[0x2C:0x30] = struct.pack(">I", 0x40)     # image (banner/icon) offset
    ent[0x30:0x32] = struct.pack(">H", 2)        # icon 0: RGB5A3
    ent[0x32:0x34] = struct.pack(">H", 3)        # icon 0 speed; 0 would mean "no icon frame"
    ent[0x34] = 0x1C                             # permissions, as the game writes them
    ent[0x35] = 0                                # copy counter
    ent[0x36:0x38] = struct.pack(">H", 0)        # first block (import_gci assigns the real one)
    ent[0x38:0x3A] = struct.pack(">H", blocks)
    ent[0x3A:0x3C] = struct.pack(">H", 0xFFFF)
    ent[0x3C:0x40] = struct.pack(">I", 0)        # comment offset
    if template is not None:
        t = template[:0x40]
        for a, b in ((0x2C, 0x30), (0x30, 0x32)):   # keep the image-format fields from the template
            ent[a:b] = t[a:b]
    return bytes(ent) + data


def decode_dlq(blob):
    """decode one download-quest file (PSODownloadQuestHeader + V2-encrypted PRS) from a download .qst,
    returning the PRS-compressed quest file. size and seed are little-endian; the cipher is the inner
    PRS cipher (crypt_data_be), the same one build_inner uses the other way round."""
    if len(blob) < 8:
        sys.exit("a download-quest file in the .qst is too short")
    dec_size = struct.unpack("<I", blob[0:4])[0]
    seed = struct.unpack("<I", blob[4:8])[0]
    body = bytes(blob[8:])
    pad = (-len(body)) % 4                        # V2 encryption works on whole 32-bit words
    out = crypt_data_be(body + b"\x00" * pad, seed)[:len(body)]
    try:
        ok = len(prs_decompress(out)) == dec_size
    except Exception:
        ok = False
    if not ok:
        sys.exit("a download-quest file in the .qst did not decode (wrong .qst format or corrupt)")
    return out


def parse_qst(data):
    """pull the quest files out of a GameCube/DC quest .qst. A .qst is a stream of the file-transfer
    commands the server would send: an open-file command (0x44 online / 0xA6 download) that names a
    file and its size, then write-file chunks (0x13 / 0xA7) of up to 0x400 bytes. Returns
    {internal_name: assembled_bytes} and whether it is a download .qst."""
    if len(data) < 4 or data[0] not in (0x44, 0xA6) or struct.unpack("<H", data[2:4])[0] != 0x3C:
        sys.exit("not a GameCube/DC quest .qst (expected an open-file command of size 0x3C at the "
                 "start); PC, Blue Burst and Xbox .qst are not supported")
    download = data[0] == 0xA6
    OPEN, WRITE = 0x38, 0x414                      # sizeof the GC open-file and write-file commands
    files = {}                                     # name -> {"size": total, "blocks": [(index, bytes)]}
    pos, n = 0, len(data)
    while pos + 4 <= n:
        cmd, flag = data[pos], data[pos + 1]
        if cmd in (0x44, 0xA6):
            body = data[pos + 4:pos + 4 + OPEN]
            if len(body) < OPEN:
                break
            name = bytes(body[0x24:0x34]).split(b"\x00")[0].decode("ascii", "replace")
            size = struct.unpack("<I", body[0x34:0x38])[0]
            files.setdefault(name, {"size": size, "blocks": []})
            pos += 4 + OPEN
        elif cmd in (0x13, 0xA7):
            body = data[pos + 4:pos + 4 + WRITE]
            if len(body) < WRITE:
                break
            name = bytes(body[0x00:0x10]).split(b"\x00")[0].decode("ascii", "replace")
            dsize = struct.unpack("<I", body[0x410:0x414])[0]
            if dsize > 0x400:
                sys.exit("a .qst write command has a bad chunk size (0x%x)" % dsize)
            f = files.get(name)
            if f is None:
                sys.exit("the .qst writes to a file %r it never opened" % name)
            f["blocks"].append((flag, bytes(body[0x10:0x10 + dsize])))
            pos += 4 + WRITE
        else:
            sys.exit("unexpected command 0x%02x in the .qst at offset %d" % (cmd, pos))
        pos = (pos + 3) & ~3                        # commands are 4-byte aligned
    out = {}
    for name, f in files.items():
        if any(i != 0 for i, _ in f["blocks"]):     # chunks carry their index: place each one
            buf = bytearray(f["size"])
            for i, ch in f["blocks"]:
                buf[i * 0x400:i * 0x400 + len(ch)] = ch
            out[name] = bytes(buf[:f["size"]])
        else:                                       # all-zero indexes: keep them in source order
            out[name] = b"".join(ch for _, ch in f["blocks"])[:f["size"]]
    return out, download


def load_component(path, force):
    return open(path, "rb").read()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--qst", help="a GameCube quest .qst (bundles the .bin and .dat); use instead of --bin/--dat")
    ap.add_argument("--bin", help="the quest .bin (script)")
    ap.add_argument("--dat", help="the quest .dat (map and enemies)")
    ap.add_argument("--serial", help="the player's serial number in decimal, as the game shows it")
    ap.add_argument("--offline", action="store_true", help="serial 0 (a character with no online serial)")
    ap.add_argument("--serial-from", help="read the serial from a card .raw, or a character or system .gci")
    ap.add_argument("--serial-seed", type=lambda s: int(s, 16), help="the system serial seed in hex, for a character .gci")
    ap.add_argument("--system", help="a system .gci or card .raw, to supply the seed for a character .gci")
    ap.add_argument("--gci-dir", help="write the two .gci files here")
    ap.add_argument("--card", help="add the quest to this memory card image")
    ap.add_argument("--index", type=int, help="even card-file index for the pair (.bin=N, .dat=N+1)")
    ap.add_argument("--title", help="name shown in the card manager (default: the quest's own name)")
    ap.add_argument("--template", help="copy the banner and icon from this .gci")
    ap.add_argument("--language", choices=sorted(LANGUAGES, key=LANGUAGES.get), default="english",
                    help="the game language the quest is listed under (default english, the USA game's)")
    ap.add_argument("--banner", help="a picture (PNG etc.) for the banner, scaled to 96x32 (3:1)")
    ap.add_argument("--icon", help="a picture for the icon, scaled to 32x32")
    ap.add_argument("--bin-compressed", dest="binc", action="store_const", const="compressed")
    ap.add_argument("--bin-raw", dest="binc", action="store_const", const="raw")
    ap.add_argument("--dat-compressed", dest="datc", action="store_const", const="compressed")
    ap.add_argument("--dat-raw", dest="datc", action="store_const", const="raw")
    args = ap.parse_args()

    if not args.gci_dir and not args.card:
        sys.exit("give an output: --gci-dir DIR and/or --card CARD.raw")
    if args.qst and (args.bin or args.dat):
        sys.exit("give either --qst, or --bin and --dat, not both")
    if not args.qst and not (args.bin and args.dat):
        sys.exit("give the quest: --qst QUEST.qst, or both --bin FILE and --dat FILE")

    serial, _ = resolve_serial(args)
    print("serial: %u (0x%08x)" % (serial, serial))

    if args.qst:
        qfiles, download = parse_qst(open(args.qst, "rb").read())
        binname = next((k for k in qfiles if k.lower().endswith(".bin")), None)
        datname = next((k for k in qfiles if k.lower().endswith(".dat")), None)
        if not binname or not datname:
            sys.exit("the .qst does not hold both a .bin and a .dat (found: %s)"
                     % (", ".join(sorted(qfiles)) or "nothing"))
        binb, datb = qfiles[binname], qfiles[datname]
        if download:                               # download .qst: files are V2-encrypted, decode them
            binb, datb = decode_dlq(binb), decode_dlq(datb)
        args.binc = args.datc = "compressed"       # the files pulled from a .qst are PRS-compressed
        print("qst: %s (%s quest)  ->  %s + %s"
              % (os.path.basename(args.qst), "download" if download else "online", binname, datname))
    else:
        binb = load_component(args.bin, args.binc)
        datb = load_component(args.dat, args.datc)

    # the quest name, from the decompressed .bin header (QuestBinHeader.name at 0x14)
    bin_plain = prs_decompress(binb) if _is_compressed(binb, args.binc, True) else binb
    quest_name = ""
    if len(bin_plain) >= 0x34:
        quest_name = bytes(bin_plain[0x14:0x34]).split(b"\0")[0].decode("ascii", "replace")
    title = args.title or (quest_name if quest_name else "DOWNLOAD QUEST")

    # The game lists a download quest only if the .bin header's language matches the game's own
    # (TQuestListVM::is_downloadable_new_entry) and its download_type (0x11) is 0 or 2. A server sets
    # both when it sends the quest (newserv create_download_quest_variant: language = the client's,
    # download_type = 0); without this a quest made as Japanese (language 0) is silently skipped.
    if len(bin_plain) < 0x14:
        sys.exit("the .bin is too short to be a quest")
    lang = LANGUAGES[args.language]
    if bin_plain[0x10] != lang or bin_plain[0x11] != 0:
        print("  .bin header: language %d -> %d (%s), download_type %d -> 0"
              % (bin_plain[0x10], lang, args.language, bin_plain[0x11]))
        patched = bytearray(bin_plain)
        patched[0x10] = lang
        patched[0x11] = 0
        binb, args.binc = bytes(patched), "raw"        # recompressed by build_inner

    banner, icon = placeholder_banner_icon()
    template = open(args.template, "rb").read() if args.template else None
    if template is not None:
        banner = template[0x40 + 0x40:0x40 + 0x40 + BANNER]
        icon = template[0x40 + 0x40 + BANNER:0x40 + 0x40 + BANNER + ICON]
    if args.banner:
        banner = image_to_rgb5a3(args.banner, 96, 32)
    if args.icon:
        icon = image_to_rgb5a3(args.icon, 32, 32)

    components = [("bin", binb, args.binc, True), ("dat", datb, args.datc, False)]
    built = []
    for kind, comp, force, is_bin in components:
        inner = build_inner(comp, force, is_bin)
        payload, size = build_payload(inner, serial)
        data, blocks = build_card_file(payload, size, "PSO EPISODE I & II", title[:31], banner, icon)
        built.append((kind, data, blocks))

    # choose the even/odd index pair
    index = args.index
    if args.card:
        card = bytearray(open(args.card, "rb").read())
        used = {n for n, _ in walk_card_files(bytes(card))}
        if index is None:
            index = QUEST_FIRST_INDEX
            while index < QUEST_INDEX_LIMIT:
                a = ("PSO______0%02d" % index).encode()
                b = ("PSO______0%02d" % (index + 1)).encode()
                if a not in used and b not in used:
                    break
                index += 2
            else:
                sys.exit("no free quest-file pair on the card (it may be full; try resize_card.py)")
    if index is None:
        index = QUEST_FIRST_INDEX

    names = ["PSO______0%02d" % index, "PSO______0%02d" % (index + 1)]
    print("quest: %r  ->  %s (.bin, %d blocks) + %s (.dat, %d blocks)"
          % (quest_name, names[0], built[0][2], names[1], built[1][2]))

    gcis = []
    for (kind, data, blocks), name in zip(built, names):
        gcis.append((name, build_gci(name, data, blocks, template)))

    if args.gci_dir:
        os.makedirs(args.gci_dir, exist_ok=True)
        for name, gci in gcis:
            out = os.path.join(args.gci_dir, "8P-GPOE-%s_00.gci" % name)
            open(out, "wb").write(gci)
            print("  wrote %s" % out)

    if args.card:
        tmp = []
        for name, gci in gcis:
            p = os.path.join(os.path.dirname(os.path.abspath(args.card)) or ".", ".%s.tmp.gci" % name)
            open(p, "wb").write(gci)
            tmp.append(p)
        imp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "import_gci.py")
        r = subprocess.run([sys.executable, "-I", imp, args.card] + tmp)
        for p in tmp:
            os.remove(p)
        if r.returncode != 0:
            sys.exit("import into the card failed")

    print("RESULT: built quest %r for serial 0x%08x" % (quest_name or title, serial))


if __name__ == "__main__":
    main()
