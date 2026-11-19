"""Splits the received byte stream into frames on inter-byte silence."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Frame:
    data: bytes
    ts: float                 # unix time of the first byte (estimated)
    gap_before: float | None  # silence before the first byte in seconds, None for the first frame

    def record(self) -> dict:
        rec = {"type": "frame", "ts": round(self.ts, 6), "len": len(self.data), "hex": self.data.hex(" ")}
        if self.gap_before is not None:
            rec["gap_ms"] = round(max(self.gap_before, 0.0) * 1000, 2)
        return rec


class Framer:
    """Bytes arrive in USB-sized chunks rather than one at a time, so the silence
    before a chunk is estimated as the time since the previous chunk arrived minus
    the time it took to transmit this chunk."""

    def __init__(self, gap: float, char_time: float, max_len: int = 1024):
        self.gap, self.char_time, self.max_len = gap, char_time, max_len
        self._buf = bytearray()
        self._start_ts = 0.0
        self._gap_before: float | None = None
        self._last_mono: float | None = None  # arrival time of the previous chunk

    def feed(self, data: bytes, t_wall: float, t_mono: float) -> list[Frame]:
        frames = []
        tx = len(data) * self.char_time
        silence = None if self._last_mono is None else (t_mono - self._last_mono) - tx
        if self._buf and silence is not None and silence >= self.gap:
            frames.append(self._take())
        if not self._buf:
            self._start_ts = t_wall - tx
            self._gap_before = silence
        self._buf += data
        self._last_mono = t_mono
        if len(self._buf) >= self.max_len:
            frames.append(self._take())
        return frames

    def poll(self, t_mono: float) -> list[Frame]:
        """Closes the pending frame once the line has been quiet for a full gap."""
        if self._buf and t_mono - self._last_mono >= self.gap:
            return [self._take()]
        return []

    def flush(self) -> list[Frame]:
        return [self._take()] if self._buf else []

    def _take(self) -> Frame:
        frame = Frame(bytes(self._buf), self._start_ts, self._gap_before)
        self._buf.clear()
        return frame
