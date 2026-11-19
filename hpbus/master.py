"""The Pi as bus master in place of the display (display unplugged).

Sends the display's cycle with the display's timing: FC15 coils, FC16
settings, FC02 status, FC04 measurements, every 0.988 s. Values not yet
understood (HR1-5, HR7-9, coil 2) are sent as the display sends them.

Safety:
- goes silent at once if it hears a request it did not send (another
  master, e.g. the display plugged back in);
- stops after 5 missed or invalid replies in a row;
- stops on any error code except 12 (the pump's comm-loss code, expected
  right after taking over);
- whenever this program stops, the bus goes quiet and the pump stops.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import serial

from .capture import DEFAULT_DIR, clock, frame_gap
from .checksums import ALGORITHMS
from .framing import Framer
from .protocol import PRESETS, Decoder, crc_ok
from .serialio import DEFAULT_DEVICE, char_time
from .store import RotatingJsonl

CYCLE = 0.988                              # seconds, as the display
OFFSETS = (0.0, 0.235, 0.490, 0.725)       # request times within a cycle, as the display
REPLY_TIMEOUT = 0.120
MAX_MISSES = 5
COMM_LOSS_CODE = 12
SETPOINT_RANGE = (15.0, 35.0)
# The display's settings write (2026-10-29) with HR0 and HR6 filled in per cycle.
DISPLAY_HOLDING = [270, 200, 280, 0, 0, 0, 0, 50, 350, 500]
COIL_BASE = 0x04                           # coil 2 is always set by the display

_crc = ALGORITHMS["crc16-modbus"][1]


def with_crc(body: bytes) -> bytes:
    return body + _crc(body).to_bytes(2, "little")


def coil_write(power: bool) -> bytes:
    return with_crc(bytes.fromhex("02 0f 00 00 00 10 02") + bytes([COIL_BASE | power, 0]))


def holding_write(setpoint: float, preset: str) -> bytes:
    if not SETPOINT_RANGE[0] <= setpoint <= SETPOINT_RANGE[1]:
        raise ValueError(f"setpoint {setpoint} outside {SETPOINT_RANGE}")
    hr = list(DISPLAY_HOLDING)
    hr[0] = round(setpoint * 10)
    hr[6] = {v: k for k, v in PRESETS.items()}[preset]
    return with_crc(bytes.fromhex("02 10 00 00 00 0a 14") + b"".join(v.to_bytes(2, "big") for v in hr))


READ_INPUTS = bytes.fromhex("02 02 00 00 00 30 78 2d")
READ_REGISTERS = bytes.fromhex("02 04 00 00 00 11 30 35")


def looks_like_request(frame: bytes) -> bool:
    """A complete, valid request to the pump: proof that another master is on the bus.
    Garbled bytes or the pump's own echoes do not count."""
    if len(frame) < 8 or frame[0] != 2 or not crc_ok(frame):
        return False
    fc, n = frame[1], len(frame)
    return (fc == 0x0F and n == 11) or (fc == 0x10 and n == 29) or (fc in (0x02, 0x04) and n == 8)


def expected_reply(request: bytes, reply: bytes) -> bool:
    if not crc_ok(reply) or reply[:2] != request[:2]:
        return False
    if request[1] in (0x0F, 0x10):
        return reply[:6] == request[:6] and len(reply) == 8   # write echo
    return len(reply) == 3 + reply[2] + 2                      # read reply


class Master:
    def __init__(self, ser, log, decoder: Decoder):
        self.ser, self.log, self.decoder = ser, log, decoder
        self.framer = Framer(frame_gap(9600, "8N1", 3.5, 2.0), char_time(9600, "8N1"))
        self.misses = 0

    def _frames(self, until: float) -> list:
        """Everything received until the deadline, as frames."""
        out = []
        while time.monotonic() < until:
            data = self.ser.read(self.ser.in_waiting or 1)
            now = time.monotonic()
            for fr in (self.framer.feed(data, time.time(), now) if data else self.framer.poll(now)):
                self.log.write(fr.record())
                out.append(fr)
        return out

    def quiet_until(self, until: float) -> None:
        """Waits; a valid request heard meanwhile means another master."""
        for fr in self._frames(until):
            if looks_like_request(fr.data):
                raise ForeignTraffic(fr.data)

    def transact(self, request: bytes) -> bool:
        self.ser.write(request)
        self.ser.flush()
        self.log.write({"type": "tx", "ts": round(time.time(), 6), "len": len(request), "hex": request.hex(" ")})
        frames = self._frames(time.monotonic() + REPLY_TIMEOUT)
        replies = [fr for fr in frames if expected_reply(request, fr.data)]
        for fr in frames:
            if fr not in replies and looks_like_request(fr.data):
                raise ForeignTraffic(fr.data)
        if not replies:
            self.misses += 1
            return False
        self.misses = 0
        self.decoder.feed(request)      # our own writes carry the state we set
        self.decoder.feed(replies[0].data)
        return True


class ForeignTraffic(Exception):
    pass


def status(decoder: Decoder) -> tuple:
    s = decoder.state()
    return (s["power"], s["setpoint"], s["preset"], s["compressor_freq"], s["run_state"], s["error_code"],
            s["discrete_inputs"])


def cmd_master(args) -> int:
    power = args.power == "on"
    requests = [coil_write(power), holding_write(args.setpoint, args.preset), READ_INPUTS, READ_REGISTERS]
    log = RotatingJsonl(Path(args.out_dir), prefix="master",
                        header={"device": args.device, "power": args.power, "setpoint": args.setpoint,
                                "preset": args.preset, "pause_at": args.pause_at, "pause_for": args.pause_for})
    try:
        ser = serial.Serial(args.device, 9600, timeout=0.002, exclusive=True)
    except serial.SerialException as e:
        print(f"Cannot open the port ({e}). Stop the capture service first.", file=sys.stderr)
        log.close()
        return 1
    ser.set_low_latency_mode(True)
    ser.reset_input_buffer()
    decoder = Decoder()
    master = Master(ser, log, decoder)
    reason = "time is up"
    try:
        # Never take over a live bus: listen first.
        print("Listening 3 s for another master...", flush=True)
        master.quiet_until(time.monotonic() + 3.0)
        print(f"Bus quiet. Master: power {args.power}, {args.setpoint} °C, {args.preset}, "
              f"for {args.seconds:g} s" + (f", pause {args.pause_for:g} s at {args.pause_at:g} s" if args.pause_for else ""),
              flush=True)
        start = time.monotonic()
        cycle_start = start
        paused = False
        last = None
        while time.monotonic() - start < args.seconds:
            elapsed = cycle_start - start
            if args.pause_for and args.pause_at <= elapsed < args.pause_at + args.pause_for:
                if not paused:
                    print(f"  {clock(time.time())}  PAUSE: polling stopped for {args.pause_for:g} s", flush=True)
                    paused = True
                master.quiet_until(cycle_start + CYCLE)
                cycle_start += CYCLE
                continue
            if paused:
                print(f"  {clock(time.time())}  RESUME polling", flush=True)
                paused = False
            for offset, request in zip(OFFSETS, requests):
                master.quiet_until(cycle_start + offset)
                master.transact(request)
            if master.misses >= MAX_MISSES and not args.keep_going:
                reason = f"{MAX_MISSES} replies missing in a row"
                break
            if decoder.complete:
                st = status(decoder)
                if st != last:
                    p, sp, pr, hz, run, err, di = st
                    print(f"  {clock(time.time())}  power {'on ' if p else 'off'} {sp} °C {pr:<8} {hz:>3} Hz"
                          f"  run {run}  error {err}  DI {di}", flush=True)
                    last = st
                if st[5] and st[5] != COMM_LOSS_CODE:
                    reason = f"error code {st[5]}"
                    break
            cycle_start += CYCLE
    except ForeignTraffic as e:
        reason = f"heard a request we did not send ({e.args[0].hex(' ')}): another master is on the bus"
    except KeyboardInterrupt:
        reason = "interrupted"
    finally:
        ser.close()
        log.close()
    print(f"Stopped ({reason}). The bus is now quiet; the pump will stop for lack of a master.")
    print(f"Logged to {log.path}")
    return 0


def add_command(sub) -> None:
    p = sub.add_parser("master", help="TRANSMIT: act as bus master in place of the display (display unplugged!)")
    p.add_argument("--power", choices=["off", "on"], default="off")
    p.add_argument("--setpoint", type=float, default=27.0)
    p.add_argument("--preset", choices=list(PRESETS.values()), default="Silent")
    p.add_argument("--seconds", type=float, default=120.0)
    p.add_argument("--pause-at", type=float, default=0.0, help="seconds after start to pause polling")
    p.add_argument("--pause-for", type=float, default=0.0, help="length of the polling pause (simulated failure)")
    p.add_argument("--keep-going", action="store_true",
                   help="keep polling when replies are missing (wiring checks with a meter)")
    p.add_argument("--device", default=DEFAULT_DEVICE)
    p.add_argument("--out-dir", default=str(DEFAULT_DIR))
    p.set_defaults(func=cmd_master)
