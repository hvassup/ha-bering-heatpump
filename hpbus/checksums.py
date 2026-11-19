"""Checksum candidates, and a search over where in a frame the checksum sits.

Every candidate is tested as "checksum == f(covered bytes) <op> constant", so
variants with a final XOR, a complement or a fixed offset are found too. The
constant is reported; 0 with op "xor" means a plain match.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from functools import lru_cache, reduce


def _reflect(value: int, bits: int) -> int:
    out = 0
    for _ in range(bits):
        out = (out << 1) | (value & 1)
        value >>= 1
    return out


@lru_cache(maxsize=None)
def _table(width: int, poly: int, refin: bool) -> tuple[int, ...]:
    top, mask = 1 << (width - 1), (1 << width) - 1
    table = []
    for byte in range(256):
        if refin:
            rpoly, c = _reflect(poly, width), byte
            for _ in range(8):
                c = (c >> 1) ^ rpoly if c & 1 else c >> 1
        else:
            c = byte << (width - 8)
            for _ in range(8):
                c = ((c << 1) ^ poly) & mask if c & top else (c << 1) & mask
        table.append(c)
    return tuple(table)


def crc(data: bytes, width: int, poly: int, init: int, refin: bool, refout: bool, xorout: int) -> int:
    """Table-driven CRC in the usual Rocksoft parameter model."""
    table, mask = _table(width, poly, refin), (1 << width) - 1
    if refin:
        c = _reflect(init, width)
        for b in data:
            c = (c >> 8) ^ table[(c ^ b) & 0xFF]
        if not refout:
            c = _reflect(c, width)
    else:
        c = init
        for b in data:
            c = ((c << 8) & mask) ^ table[((c >> (width - 8)) ^ b) & 0xFF]
        if refout:
            c = _reflect(c, width)
    return c ^ xorout


def _crc(*params):
    return lambda data: crc(data, *params)


# name -> (checksum size in bytes, function, is an additive sum)
ALGORITHMS = {
    "crc16-modbus":      (2, _crc(16, 0x8005, 0xFFFF, True, True, 0), False),
    "crc16-arc":         (2, _crc(16, 0x8005, 0x0000, True, True, 0), False),
    "crc16-usb":         (2, _crc(16, 0x8005, 0xFFFF, True, True, 0xFFFF), False),
    "crc16-maxim":       (2, _crc(16, 0x8005, 0x0000, True, True, 0xFFFF), False),
    "crc16-ccitt-false": (2, _crc(16, 0x1021, 0xFFFF, False, False, 0), False),
    "crc16-xmodem":      (2, _crc(16, 0x1021, 0x0000, False, False, 0), False),
    "crc16-kermit":      (2, _crc(16, 0x1021, 0x0000, True, True, 0), False),
    "crc16-x25":         (2, _crc(16, 0x1021, 0xFFFF, True, True, 0xFFFF), False),
    "crc8":              (1, _crc(8, 0x07, 0x00, False, False, 0), False),
    "crc8-maxim":        (1, _crc(8, 0x31, 0x00, True, True, 0), False),
    "sum8":              (1, lambda d: sum(d) & 0xFF, True),
    "sum16":             (2, lambda d: sum(d) & 0xFFFF, True),
    "xor8":              (1, lambda d: reduce(lambda a, b: a ^ b, d, 0), False),
}


@dataclass
class Hit:
    algorithm: str
    op: str          # how the checksum relates to f(data): "xor", "minus" (cs - f) or "plus" (cs + f)
    constant: int
    size: int        # checksum bytes
    order: str       # byte order of a 2-byte checksum
    start: int       # first covered byte
    trailer: int     # bytes after the checksum (e.g. an end marker)
    ratio: float     # share of distinct frames that satisfy it
    n: int           # distinct frames tested
    fixed_bytes: int = 0  # checksum bytes that are the same in every frame

    def offsets(self, length: int) -> list[int]:
        end = length - self.trailer
        return list(range(end - self.size, end))

    def describe(self) -> str:
        k = f"0x{self.constant:0{self.size * 2}x}"
        if self.op == "xor":
            rel = f"cs = f ^ {k}" if self.constant else "cs = f"
        elif self.op == "minus":
            rel = f"cs = f + {k}"
        else:
            rel = f"cs = {k} - f"
        order = f", {self.order}-endian" if self.size == 2 else ""
        trailer = f", then {self.trailer} trailing byte(s)" if self.trailer else ""
        return (f"{self.algorithm}: {rel} over bytes [{self.start}:-{self.size + self.trailer}]"
                f"{order}{trailer}  ({self.ratio:.0%} of {self.n})")


def search(payloads, max_start: int = 3, max_trailer: int = 1, min_frames: int = 4,
           sample: int = 300) -> list[Hit]:
    """Tests every algorithm at every position. Returns hits, best first."""
    distinct = list(dict.fromkeys(payloads))[:sample]
    hits = []
    for name, (size, fn, additive) in ALGORITHMS.items():
        mask = (1 << (8 * size)) - 1
        ops = ("xor", "minus", "plus") if additive else ("xor",)
        for start in range(max_start + 1):
            for trailer in range(max_trailer + 1):
                cases = set()
                for p in distinct:
                    end = len(p) - trailer - size
                    if end > start:
                        cases.add((p[start:end], p[end:end + size]))
                # A checksum that never changes "matches" any constant relation; skip those positions.
                if len(cases) < min_frames or len({cs for _, cs in cases}) < 3:
                    continue
                # Checksum bytes that never change are more likely a marker than part of the checksum.
                fixed = sum(len({cs[k] for _, cs in cases}) == 1 for k in range(size))
                values = [(fn(data), cs) for data, cs in cases]
                for order in (("little", "big") if size == 2 else ("big",)):
                    keys = {op: Counter() for op in ops}
                    for v, cs_bytes in values:
                        cs = int.from_bytes(cs_bytes, order)
                        keys["xor"][cs ^ v] += 1
                        if additive:
                            keys["minus"][(cs - v) & mask] += 1
                            keys["plus"][(cs + v) & mask] += 1
                    for op, counter in keys.items():
                        constant, count = counter.most_common(1)[0]
                        hits.append(Hit(name, op, constant, size, order, start, trailer,
                                        count / len(values), len(values), fixed))
    # Prefer high agreement, then checksums whose bytes all vary, then plain matches,
    # then the simplest position.
    hits.sort(key=lambda h: (-h.ratio, h.fixed_bytes, h.constant != 0, h.op != "xor", h.start + h.trailer,
                             -h.size))
    return hits


def best(payloads, **kwargs) -> Hit | None:
    hits = search(payloads, **kwargs)
    return hits[0] if hits else None
