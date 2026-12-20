"""PRS (LZ + control-bit) codec for Phantom Star Online archives.

The decompressor mirrors ``PrsDecoder::prs_decompress`` in zeroz41/pso-decomp
(src/pso/system/prs.cpp). Control bits are read LSB-first, one byte at a time:

    bit 1              -> copy one literal byte
    bit 0, bit 0       -> short copy: 2 size bits + 1 offset byte
    bit 0, bit 1       -> long copy:  2 bytes (13-bit offset, 3-bit size),
                          with an optional extra length byte; 0x0000 ends it

The compressor emits a bitstream the decompressor above accepts. It is a plain
greedy matcher, so its output is valid but not byte-identical to Sega's packer.
"""

WINDOW = 0x2000      # max back-distance for a long copy (8192 bytes)
MAX_MATCH = 256      # longest length the format can encode in one copy
MIN_MATCH = 3        # shortest match worth encoding here


def prs_decompress(data):
    """Decompress a PRS stream, returning the raw bytes."""
    out = bytearray()
    src = 0
    control = 0
    bits_left = 0

    def read_byte():
        nonlocal src
        b = data[src]
        src += 1
        return b

    def read_bit():
        nonlocal control, bits_left
        if bits_left == 0:
            control = read_byte()
            bits_left = 8
        bit = control & 1
        control >>= 1
        bits_left -= 1
        return bit

    while True:
        # Run of literal bytes, each flagged by a 1 control bit.
        while read_bit():
            out.append(read_byte())

        if read_bit():
            # Long copy: 13-bit offset, 3-bit size, optional extra length byte.
            lo = read_byte()
            hi = read_byte()
            if (hi | lo) == 0:
                break                       # end-of-stream marker
            offset = ((hi << 5) | (lo >> 3)) - 0x2000
            size = lo & 7
            size = size + 2 if size else read_byte() + 1
        else:
            # Short copy: 2 size bits then a single offset byte.
            size = (read_bit() << 1) + read_bit() + 2
            offset = read_byte() - 0x100

        pos = len(out) + offset             # absolute back-reference
        for _ in range(size):
            out.append(out[pos])            # byte-by-byte: copies may overlap
            pos += 1

    return bytes(out)


class _BitWriter:
    """Builds a PRS stream, lazily allocating each control byte in place."""

    def __init__(self):
        self.out = bytearray()
        self._ctrl = None       # index of the control byte being filled
        self._nbits = 8         # bits already used in it (8 forces a new one)

    def bit(self, value):
        if self._nbits == 8:
            self._ctrl = len(self.out)
            self.out.append(0)
            self._nbits = 0
        if value:
            self.out[self._ctrl] |= 1 << self._nbits
        self._nbits += 1

    def byte(self, value):
        self.out.append(value & 0xFF)


def _emit_copy(w, dist, length):
    """Encode one back-reference (distance ``dist``, ``length`` bytes)."""
    if dist <= 0x100 and length <= 5:
        # Short copy: distance 1..256, length 2..5.
        w.bit(0)
        w.bit(0)
        size = length - 2
        w.bit((size >> 1) & 1)
        w.bit(size & 1)
        w.byte(0x100 - dist)                # byte b decodes to b - 256 = -dist
    else:
        # Long copy: distance 1..8192, length 3..256.
        w.bit(0)
        w.bit(1)
        off13 = (0x2000 - dist) & 0x1FFF
        lo = (off13 & 0x1F) << 3
        hi = (off13 >> 5) & 0xFF
        if length <= 9:
            w.byte(lo | (length - 2))       # size field 1..7
            w.byte(hi)
        else:
            w.byte(lo)                      # size field 0 -> extra length byte
            w.byte(hi)
            w.byte(length - 1)              # decodes to (length - 1) + 1


def prs_compress(data):
    """Compress ``data`` into a PRS stream the decompressor above accepts."""
    w = _BitWriter()
    n = len(data)
    heads = {}              # 3-byte key -> recent source positions
    i = 0

    def remember(pos):
        if pos + MIN_MATCH <= n:
            heads.setdefault(bytes(data[pos:pos + MIN_MATCH]), []).append(pos)

    while i < n:
        best_len = 0
        best_dist = 0
        if i + MIN_MATCH <= n:
            candidates = heads.get(bytes(data[i:i + MIN_MATCH]))
            if candidates:
                window_start = i - WINDOW
                max_len = min(MAX_MATCH, n - i)
                for p in reversed(candidates[-256:]):   # newest first
                    if p < window_start:
                        break
                    length = 0
                    while length < max_len and data[p + length] == data[i + length]:
                        length += 1
                    if length > best_len:
                        best_len = length
                        best_dist = i - p
                        if length == max_len:
                            break

        if best_len >= MIN_MATCH:
            _emit_copy(w, best_dist, best_len)
            for pos in range(i, i + best_len):
                remember(pos)
            i += best_len
        else:
            w.bit(1)
            w.byte(data[i])
            remember(i)
            i += 1

    # End marker: a long copy whose two offset bytes are zero.
    w.bit(0)
    w.bit(1)
    w.byte(0)
    w.byte(0)
    return bytes(w.out)
