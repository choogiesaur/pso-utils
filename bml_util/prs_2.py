"""PRS (LZ + control-bit) codec for Phantom Star Online archives.

The decompressor mirrors ``PrsDecoder::prs_decompress`` in zeroz41/pso-decomp
(src/pso/system/prs.cpp). Control bits are read LSB-first, one byte at a time:

    bit 1              -> copy one literal byte
    bit 0, bit 0       -> short copy: 2 size bits + 1 offset byte
    bit 0, bit 1       -> long copy:  2 bytes (13-bit offset, 3-bit size),
                          with an optional extra length byte; 0x0000 ends it

The compressor finds the cheapest possible encoding (in bits) with dynamic
programming, so its output is valid and typically a little smaller than the
original Sega encoder's. It is not byte-identical to Sega's output.
"""

WINDOW = 0x2000        # max back-distance for a long copy (8192 bytes)
SHORT_WINDOW = 0x100   # max back-distance for a short copy (256 bytes)
MAX_MATCH = 256        # longest length one copy can encode
MAX_CHAIN = 2048       # candidate positions examined per input position

# Encoded cost of each token, in bits (control bits + data bytes).
COST_LITERAL = 1 + 8
COST_SHORT = 4 + 8             # lengths 2..5, distance 1..256
COST_LONG = 2 + 16             # lengths 3..9
COST_LONG_EXTRA = COST_LONG + 8  # lengths 10..256 (extra length byte)


# --------------------------------------------------------------------------- #
# Decompression
# --------------------------------------------------------------------------- #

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


# --------------------------------------------------------------------------- #
# Compression
# --------------------------------------------------------------------------- #

class _BitWriter:
    """Builds a PRS stream, lazily allocating each control byte in place."""

    def __init__(self):
        self.out = bytearray()
        self._ctrl = 0          # index of the control byte being filled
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


def _emit_literal(w, value):
    w.bit(1)
    w.byte(value)


def _emit_copy(w, dist, length):
    """Encode one back-reference (distance ``dist``, ``length`` bytes)."""
    if dist <= SHORT_WINDOW and length <= 5:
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
        hi = off13 >> 5
        if length <= 9:
            w.byte(lo | (length - 2))       # size field 1..7
            w.byte(hi)
        else:
            w.byte(lo)                      # size field 0 -> extra length byte
            w.byte(hi)
            w.byte(length - 1)              # decodes to (length - 1) + 1


def _emit_end(w):
    """End marker: a long copy whose two offset bytes are zero."""
    w.bit(0)
    w.bit(1)
    w.byte(0)
    w.byte(0)


def _find_matches(data):
    """For every position find the longest nearby and longest overall match.

    Returns four lists indexed by position:
        near_len / near_dist  - best match within SHORT_WINDOW (length >= 2)
        far_len  / far_dist   - best match within WINDOW      (length >= 3)
    """
    n = len(data)
    near_len = [0] * n
    near_dist = [0] * n
    far_len = [0] * n
    far_dist = [0] * n
    chains = {}             # 2-byte key -> ascending list of positions

    for i in range(n - 1):
        key = bytes(data[i:i + 2])
        positions = chains.setdefault(key, [])
        limit = min(MAX_MATCH, n - i)
        for tries, p in enumerate(reversed(positions)):    # newest first
            dist = i - p
            if dist > WINDOW or tries >= MAX_CHAIN:
                break
            length = 2
            while length < limit and data[p + length] == data[i + length]:
                length += 1
            if dist <= SHORT_WINDOW and length > near_len[i]:
                near_len[i], near_dist[i] = length, dist
            if length >= 3 and length > far_len[i]:
                far_len[i], far_dist[i] = length, dist
            if length == limit:
                break
        positions.append(i)

    return near_len, near_dist, far_len, far_dist


def prs_compress(data):
    """Compress ``data`` into a PRS stream the decompressor above accepts."""
    data = bytes(data)
    n = len(data)
    near_len, near_dist, far_len, far_dist = _find_matches(data)

    # best[i] = fewest bits needed to encode data[:i]; step[i] remembers how.
    infinity = float("inf")
    best = [infinity] * (n + 1)
    step = [None] * (n + 1)         # (previous index, distance, length)
    best[0] = 0

    def relax(frm, to, cost, dist, length):
        if best[frm] + cost < best[to]:
            best[to] = best[frm] + cost
            step[to] = (frm, dist, length)

    for i in range(n):
        relax(i, i + 1, COST_LITERAL, 0, 1)
        for length in range(2, min(5, near_len[i]) + 1):
            relax(i, i + length, COST_SHORT, near_dist[i], length)
        for length in range(3, far_len[i] + 1):
            cost = COST_LONG if length <= 9 else COST_LONG_EXTRA
            relax(i, i + length, cost, far_dist[i], length)

    # Walk the chosen path backwards, then emit it forwards.
    path = []
    pos = n
    while pos > 0:
        frm, dist, length = step[pos]
        path.append((frm, dist, length))
        pos = frm
    path.reverse()

    w = _BitWriter()
    for start, dist, length in path:
        if length == 1 and dist == 0:
            _emit_literal(w, data[start])
        else:
            _emit_copy(w, dist, length)
    _emit_end(w)
    return bytes(w.out)
