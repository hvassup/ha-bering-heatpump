"""Commands: scan (find the line settings), capture (log frames) and note
(annotate a running capture). All of them only ever read from the bus."""
from __future__ import annotations

import json
import os
import queue
import signal
import socket
import sys
import threading
import time
from collections import Counter
from pathlib import Path

import serial

from . import checksums
from .framing import Framer
from .serialio import DEFAULT_DEVICE, FORMATS, PassivePort, char_time
from .store import RotatingJsonl

DEFAULT_DIR = Path.home() / "heatpump-bus" / "captures"
SCAN_BAUDS = [9600, 4800, 19200, 38400, 2400, 57600, 115200]
SCAN_FORMATS = ["8N1", "8E1", "8N2"]
STATS_INTERVAL = 60.0


def frame_gap(baud: int, fmt: str, gap_chars: float, min_gap_ms: float) -> float:
    return max(gap_chars * char_time(baud, fmt), min_gap_ms / 1000)


def note_record(text: str, ts: float | None = None) -> dict:
    return {"type": "note", "ts": round(ts if ts is not None else time.time(), 6), "text": text.strip()}


def clock(ts: float) -> str:
    """Local time of day with milliseconds."""
    return time.strftime("%H:%M:%S", time.localtime(ts)) + f".{int(ts * 1000) % 1000:03d}"


def socket_path(out_dir) -> Path:
    return Path(out_dir) / "notes.sock"


# ---------------------------------------------------------------- scan

def listen(device: str, baud: int, fmt: str, seconds: float, gap_chars: float, min_gap_ms: float):
    ct = char_time(baud, fmt)
    framer = Framer(frame_gap(baud, fmt, gap_chars, min_gap_ms), ct)
    frames = []
    with PassivePort(device, baud, fmt) as port:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            data = port.read()
            now = time.monotonic()
            frames += framer.feed(data, time.time(), now) if data else framer.poll(now)
    return frames + framer.flush()


def score(frames) -> dict:
    payloads = [f.data for f in frames]
    nbytes = sum(map(len, payloads))
    if not payloads:
        return {"frames": 0, "bytes": 0, "lengths": "", "repeat": 0.0, "checksum": 0.0, "zeros": 0.0,
                "score": 0.0, "hit": None}
    lengths = Counter(map(len, payloads))
    top_lengths = sum(c for _, c in lengths.most_common(3)) / len(payloads)
    repeat = sum(c for c in Counter(payloads).values() if c > 1) / len(payloads)
    hit = checksums.best(payloads, sample=100)
    cs = hit.ratio if hit else 0.0
    zeros = sum(p.count(0) for p in payloads) / nbytes
    return {
        "frames": len(payloads), "bytes": nbytes,
        "lengths": ",".join(str(n) for n, _ in lengths.most_common(3)),
        "repeat": repeat, "checksum": cs, "zeros": zeros,
        # A valid checksum is by far the strongest evidence for correct line settings.
        "score": 0.25 * top_lengths + 0.25 * repeat + 0.5 * cs, "hit": hit,
    }


def cmd_scan(args) -> int:
    print(f"Listening on {args.device}, {args.seconds:g} s per setting (receive only).")
    print(f"{'baud':>7} {'fmt':>4} {'frames':>6} {'bytes':>6} {'lengths':>12} "
          f"{'repeat':>6} {'cksum':>6} {'0x00':>5} {'score':>5}  checksum")
    results = []
    for baud in args.bauds:
        for fmt in args.formats:
            try:
                frames = listen(args.device, baud, fmt, args.seconds, args.gap_chars, args.min_gap_ms)
            except serial.SerialException as e:
                print(f"Cannot open the port ({e}). Is the capture service running?", file=sys.stderr)
                return 1
            s = score(frames)
            results.append((s["score"], baud, fmt, s))
            print(f"{baud:>7} {fmt:>4} {s['frames']:>6} {s['bytes']:>6} {s['lengths']:>12} "
                  f"{s['repeat']:>6.0%} {s['checksum']:>6.0%} {s['zeros']:>5.0%} {s['score']:>5.2f}  "
                  f"{s['hit'].describe() if s['hit'] and s['hit'].ratio >= 0.9 else '-'}", flush=True)
    if not any(s["bytes"] for *_, s in results):
        print("\nNo bytes at any setting: no signal reaches the adapter. Check that the display is "
              "connected and powered, and the A/B/GND wiring of the tap.")
        return 2
    top, baud, fmt, _ = max(results, key=lambda r: r[0])
    print(f"\nBest: {baud} baud {fmt} (score {top:.2f}).")
    print("Note: a UART checks only the first stop bit when receiving, so 8N1 and 8N2 traffic "
          "look the same here. Parity mismatches show up as extra 0x00 bytes.")
    return 0


# ------------------------------------------------------------- capture

class NoteInbox:
    """Collects annotations from 'hpbus note' (over a Unix socket) and from stdin."""

    def __init__(self, path: Path):
        self.path = path
        self.path.unlink(missing_ok=True)
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self._sock.bind(str(path))
        self._sock.setblocking(False)
        os.chmod(path, 0o660)
        self._local: queue.SimpleQueue = queue.SimpleQueue()

    def put(self, text: str) -> None:
        if text.strip():
            self._local.put(note_record(text))

    def drain(self) -> list[dict]:
        notes = []
        while True:
            try:
                msg = self._sock.recv(65536)
            except BlockingIOError:
                break
            try:
                rec = json.loads(msg)
                notes.append(note_record(str(rec["text"]), float(rec["ts"])))
            except (ValueError, KeyError, TypeError):
                notes.append(note_record(msg.decode("utf-8", "replace")))
        while not self._local.empty():
            notes.append(self._local.get())
        return notes

    def close(self) -> None:
        self._sock.close()
        self.path.unlink(missing_ok=True)

    def __enter__(self) -> NoteInbox:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _read_stdin(inbox: NoteInbox) -> None:
    for line in sys.stdin:
        inbox.put(line)


class StatePublisher:
    """Decodes frames and hands the state to MQTT. MQTT problems are reported
    but never stop the capture."""

    STALE_AFTER = 15.0  # seconds without a valid frame before going unavailable

    def __init__(self, args):
        from . import mqtt  # paho is only needed when publishing
        from .protocol import Decoder
        self.decoder = Decoder()
        self.publisher = mqtt.Publisher(args.mqtt_host, args.mqtt_port, args.mqtt_user,
                                        os.environ.get("HPBUS_MQTT_PASSWORD"), interval=args.mqtt_interval)
        self._last_valid: float | None = None
        self._last_error = 0.0

    def frame(self, data: bytes, now: float) -> None:
        if not self.decoder.feed(data):
            return
        self._last_valid = now
        if self.decoder.complete:
            self._guard(lambda: (self.publisher.set_available(True), self.publisher.update(self.decoder.state(), now)), now)

    def tick(self, now: float) -> None:
        if self._last_valid is not None and now - self._last_valid > self.STALE_AFTER:
            self._guard(lambda: self.publisher.set_available(False), now)

    def _guard(self, action, now: float) -> None:
        try:
            action()
        except Exception as e:  # keep logging whatever MQTT does
            if now - self._last_error > 60:
                print(f"mqtt: {e!r}", file=sys.stderr, flush=True)
                self._last_error = now

    def close(self) -> None:
        self.publisher.close()


def cmd_capture(args) -> int:
    ct = char_time(args.baud, args.format)
    gap = frame_gap(args.baud, args.format, args.gap_chars, args.min_gap_ms)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())

    with PassivePort(args.device, args.baud, args.format) as port, NoteInbox(socket_path(out)) as inbox:
        log = RotatingJsonl(out, max_bytes=args.max_file_mb * 1_000_000, keep_bytes=args.keep_mb * 1_000_000,
                            header={"device": args.device, "baud": args.baud, "format": args.format,
                                    "gap_ms": round(gap * 1000, 3), "low_latency": port.low_latency})
        state = StatePublisher(args) if args.mqtt_host else None
        try:
            framer = Framer(gap, ct)
            interactive = sys.stdin.isatty()
            if interactive:
                threading.Thread(target=_read_stdin, args=(inbox,), daemon=True).start()
            print(f"Capturing {args.baud} {args.format}, frame gap {gap * 1000:.2f} ms, "
                  f"low latency {'on' if port.low_latency else 'OFF'}, to {log.path}", flush=True)
            if interactive:
                print("Type an annotation and press Enter to log it. Ctrl-C stops.", flush=True)
            stats: Counter = Counter()
            next_stats = time.monotonic() + STATS_INTERVAL
            while not stop.is_set():
                data = port.read()
                now = time.monotonic()
                frames = framer.feed(data, time.time(), now) if data else framer.poll(now)
                for fr in frames:
                    log.write(fr.record())
                    stats["frames"] += 1
                    stats["bytes"] += len(fr.data)
                    if state:
                        state.frame(fr.data, now)
                    if args.echo:
                        print(f"{clock(fr.ts)} {len(fr.data):3d}  {fr.data.hex(' ')}", flush=True)
                for note in inbox.drain():
                    log.write(note)
                    print(f"note logged: {note['text']}", flush=True)
                if state:
                    state.tick(now)
                if now >= next_stats:
                    log.write({"type": "stats", "ts": round(time.time(), 6), "interval_s": STATS_INTERVAL,
                               "frames": stats["frames"], "bytes": stats["bytes"]})
                    if not stats["frames"]:
                        print("warning: no frames in the last minute", file=sys.stderr, flush=True)
                    stats.clear()
                    next_stats += STATS_INTERVAL
            for fr in framer.flush():
                log.write(fr.record())
        finally:
            log.close()
            if state:
                state.close()
    return 0


# ---------------------------------------------------------------- note

def cmd_note(args) -> int:
    path = socket_path(args.out_dir)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)

    def send(text: str) -> None:
        sock.sendto(json.dumps({"ts": time.time(), "text": text}).encode(), str(path))

    try:
        if args.text:
            send(" ".join(args.text))
            return 0
        print("Type an annotation and press Enter right after each action (Ctrl-D to quit).")
        for line in sys.stdin:
            if line.strip():
                send(line.strip())
                print(f"  logged at {time.strftime('%H:%M:%S')}")
    except (FileNotFoundError, ConnectionRefusedError):
        print(f"No capture is running (no socket at {path}).", file=sys.stderr)
        return 1
    return 0


def add_commands(sub) -> None:
    def common(p):
        p.add_argument("--device", default=DEFAULT_DEVICE)
        p.add_argument("--gap-chars", type=float, default=3.5,
                       help="silence that ends a frame, in character times (default 3.5)")
        p.add_argument("--min-gap-ms", type=float, default=2.0,
                       help="lower bound for the frame gap; USB timing jitter is ~1 ms (default 2)")

    p = sub.add_parser("scan", help="try baud rates and formats, report which gives repeating frames")
    common(p)
    p.add_argument("--seconds", type=float, default=8.0, help="listening time per setting")
    p.add_argument("--bauds", type=lambda s: [int(b) for b in s.split(",")], default=SCAN_BAUDS)
    p.add_argument("--formats", type=lambda s: s.upper().split(","), default=SCAN_FORMATS)
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("capture", help="log frames and annotations to rotating JSON Lines files")
    common(p)
    p.add_argument("--baud", type=int, default=9600)
    p.add_argument("--format", default="8N1", choices=sorted(FORMATS))
    p.add_argument("--out-dir", default=str(DEFAULT_DIR))
    p.add_argument("--max-file-mb", type=int, default=20, help="rotate after this size (default 20)")
    p.add_argument("--keep-mb", type=int, default=2000, help="delete oldest archives beyond this (default 2000)")
    p.add_argument("--echo", action="store_true", help="print every frame")
    p.add_argument("--mqtt-host", help="publish state to this MQTT broker (Home Assistant discovery)")
    p.add_argument("--mqtt-port", type=int, default=1883)
    p.add_argument("--mqtt-user", default=os.environ.get("HPBUS_MQTT_USER"),
                   help="default: $HPBUS_MQTT_USER; the password is read from $HPBUS_MQTT_PASSWORD")
    p.add_argument("--mqtt-interval", type=float, default=10.0,
                   help="seconds between routine state updates; key changes go out at once (default 10)")
    p.set_defaults(func=cmd_capture)

    p = sub.add_parser("note", help="annotate a running capture (interactive if no text is given)")
    p.add_argument("text", nargs="*")
    p.add_argument("--out-dir", default=str(DEFAULT_DIR))
    p.set_defaults(func=cmd_note)
