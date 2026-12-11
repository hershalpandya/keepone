"""OneDrive QuickXorHash, pure Python.

Specification (Microsoft Graph docs): a 160-bit accumulator. Byte number ``i``
of the file is XOR-ed into the accumulator at bit offset ``(i * 11) mod 160``
(wrapping around the 160-bit boundary). At the end the file length, as a 64-bit
little-endian integer, is XOR-ed into the last 8 bytes of the 20-byte result.

Because gcd(11, 160) == 1 and 160 * 11 is a multiple of 160, byte positions
repeat their bit offset every 160 bytes. So we first XOR-fold the data into 160
"slots" (slot j = XOR of all bytes whose position is j mod 160) using fast
big-integer operations, and only place those 160 bytes into the accumulator at
the very end. This makes the hash fast enough for terabytes without numpy.
"""

from __future__ import annotations

import base64

WIDTH_BITS = 160
SHIFT = 11
BLOCK = 160  # bytes after which the bit offsets repeat
_BLOCK_BITS = BLOCK * 8
_BLOCK_MASK = (1 << _BLOCK_BITS) - 1


def _fold(data: bytes) -> int:
    """XOR all 160-byte blocks of ``data`` together (little-endian int)."""
    if not data:
        return 0
    nblocks = -(-len(data) // BLOCK)
    # pad block count up to a power of two so we can fold by halves
    p = 1
    while p < nblocks:
        p <<= 1
    x = int.from_bytes(data, "little")  # zero padding is implicit at the top
    width_blocks = p
    while width_blocks > 1:
        half_bits = (width_blocks // 2) * _BLOCK_BITS
        x = (x >> half_bits) ^ (x & ((1 << half_bits) - 1))
        width_blocks //= 2
    return x & _BLOCK_MASK


def _rotate_slots(slots: int, offset: int) -> int:
    """Move slot j to slot (j + offset) mod 160 (byte-wise rotate left)."""
    offset %= BLOCK
    if offset == 0:
        return slots
    bits = offset * 8
    return ((slots << bits) | (slots >> (_BLOCK_BITS - bits))) & _BLOCK_MASK


class QuickXorHash:
    """hashlib-like object: ``update()``, ``digest()``, ``hexdigest()``, ``b64digest()``."""

    name = "quickxor"
    digest_size = WIDTH_BITS // 8

    def __init__(self, data: bytes = b"") -> None:
        self._slots = 0
        self._length = 0
        if data:
            self.update(data)

    def update(self, data: bytes) -> None:
        if not data:
            return
        folded = _fold(bytes(data))
        self._slots ^= _rotate_slots(folded, self._length % BLOCK)
        self._length += len(data)

    def digest(self) -> bytes:
        acc = 0
        slots = self._slots
        for j in range(BLOCK):
            b = (slots >> (8 * j)) & 0xFF
            if not b:
                continue
            off = (j * SHIFT) % WIDTH_BITS
            v = b << off
            acc ^= (v & ((1 << WIDTH_BITS) - 1)) ^ (v >> WIDTH_BITS)
        out = bytearray(acc.to_bytes(self.digest_size, "little"))
        length_bytes = (self._length & 0xFFFFFFFFFFFFFFFF).to_bytes(8, "little")
        for i, lb in enumerate(length_bytes):
            out[self.digest_size - 8 + i] ^= lb
        return bytes(out)

    def hexdigest(self) -> str:
        return self.digest().hex()

    def b64digest(self) -> str:
        """The form returned by Microsoft Graph (``quickXorHash``)."""
        return base64.b64encode(self.digest()).decode("ascii")

    def copy(self) -> "QuickXorHash":
        c = QuickXorHash()
        c._slots, c._length = self._slots, self._length
        return c


def reference_quickxor(data: bytes) -> bytes:
    """Slow, byte-by-byte implementation straight from the spec (used in tests)."""
    acc = 0
    mask = (1 << WIDTH_BITS) - 1
    for i, b in enumerate(data):
        off = (i * SHIFT) % WIDTH_BITS
        v = b << off
        acc ^= (v & mask) ^ (v >> WIDTH_BITS)
    out = bytearray(acc.to_bytes(20, "little"))
    for i, lb in enumerate(len(data).to_bytes(8, "little")):
        out[12 + i] ^= lb
    return bytes(out)


def normalize_quickxor(value: str) -> str:
    """Accept hex (rclone) or base64 (Graph API) and return lowercase hex."""
    value = value.strip()
    if len(value) == 40:
        try:
            bytes.fromhex(value)
            return value.lower()
        except ValueError:
            pass
    return base64.b64decode(value).hex()
