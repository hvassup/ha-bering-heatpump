"""Transmitting on the bus, limited to the test steps approved so far.

Kept apart from the passive tools on purpose. A run sends exactly one frame,
placed in the quiet gap after the pump's reply to the display's last request
of a cycle (the display's next request follows ~205 ms later).

Steps:
  read      one FC04 "read input registers" request, as the display sends it
  noop      the display's own most recent FC16 settings write, byte for byte
  setpoint  that same write with only HR0 (setpoint) changed to --value; the
            display restores its own value on its next write (< 1 s later)
  hold      repeat the setpoint write after every display write for --seconds
            (max 120), so the pump runs on --value nearly all the time; stops
            at once if the pump reports an error code
  poweroff  the display's most recent FC15 coil write with coil 0 (power)
            cleared, sent once; the display switches power back on with its
            next write (~1 s later)
  holdon    with the display set to off: after each display coil write, send
            it again with coil 0 (power) set, for --seconds (max 420); stops
            at once on an error code. When it stops, the display's "off" wins
"""
from __future__ import annotations

import collections
import sys
import time
from pathlib import Path

import serial

from .capture import DEFAULT_DIR, clock, frame_gap
from .framing import Framer
from .checksums import ALGORITHMS
from .protocol import crc_ok
from .serialio import DEFAULT_DEVICE, char_time
from .store import RotatingJsonl

READ_INPUTS = bytes.fromhex("02 04 00 00 00 11 30 35")
DISPLAY_WRITE_HEADER = bytes.fromhex("02 10 00 00 00 0a 14")
SEND_DELAY = 0.040   # seconds into the gap after the trigger frame
LISTEN_AFTER = 5.0   # seconds to keep logging after sending
MAX_SETPOINT_CHANGE = 2.0  # default limit, °C away from the display's own setpoint
SETPOINT_RANGE = (15.0, 35.0)
WRITE_ACK = bytes.fromhex("02 10 00 00 00 0a 40 3d")
HOLD_LIMIT = 120.0
LISTEN_AFTER_HOLD = 20.0


def with_setpoint(display_write: bytes, celsius: float, max_change: float = MAX_SETPOINT_CHANGE) -> bytes:
    """The display's FC16 write with HR0 replaced and the CRC recomputed."""
    current = int.from_bytes(display_write[7:9], "big") / 10
    if not SETPOINT_RANGE[0] <= celsius <= SETPOINT_RANGE[1]:
        raise ValueError(f"{celsius} °C is outside {SETPOINT_RANGE}")
    if abs(celsius - current) > max_change:
        raise ValueError(f"{celsius} °C is more than {max_change} °C from the display's {current} °C")
    body = display_write[:7] + round(celsius * 10).to_bytes(2, "big") + display_write[9:-2]
    return body + ALGORITHMS["crc16-modbus"][1](body).to_bytes(2, "little")


def is_trigger(frame: bytes) -> bool:
    """The pump's FC04 reply: the last transaction of a display cycle."""
    return len(frame) == 39 and frame[:3] == b"\x02\x04\x22" and crc_ok(frame)


def is_display_write(frame: bytes) -> bool:
    return len(frame) == 29 and frame[:7] == DISPLAY_WRITE_HEADER and crc_ok(frame)


COIL_WRITE_HEADER = bytes.fromhex("02 0f 00 00 00 10 02")
COIL_ACK = bytes.fromhex("02 0f 00 00 00 10 54 34")
WATCH_AFTER_POWEROFF = 240.0


def is_display_coil_write(frame: bytes) -> bool:
    return len(frame) == 11 and frame[:7] == COIL_WRITE_HEADER and crc_ok(frame)


def with_power_off(coil_write: bytes) -> bytes:
    """The display's FC15 write with coil 0 (power) cleared and the CRC recomputed."""
    body = coil_write[:7] + bytes([coil_write[7] & ~1 & 0xFF]) + coil_write[8:-2]
    return body + ALGORITHMS["crc16-modbus"][1](body).to_bytes(2, "little")


def status_key(decoder) -> tuple:
    s = decoder.state()
    return s["power"], s["compressor_freq"], s["run_state"], s["error_code"], s["discrete_inputs"]


def status_line(ts: float, decoder) -> str:
    power, freq, run, error, di = status_key(decoder)
    return (f"  {clock(ts)}  power(display) {'on ' if power else 'off'}  {freq:>3} Hz"
            f"  run {run}  error {error}  DI {di}")


def cmd_poweroff(args, ser, log, framer) -> int:
    """Sends one power-off coil write, then watches the pump for a few minutes."""
    from .protocol import Decoder
    decoder = Decoder()
    prev: bytes = b""
    sent_at: float | None = None
    give_up = time.monotonic() + args.timeout
    last_key = None
    while True:
        data = ser.read(ser.in_waiting or 1)
        now = time.monotonic()
        frames = framer.feed(data, time.time(), now) if data else framer.poll(now)
        send_now = False
        for fr in frames:
            log.write(fr.record())
            decoder.feed(fr.data)
            # Trigger on the pump's ack to a display coil write that has power on.
            if sent_at is None and fr.data == COIL_ACK and is_display_coil_write(prev) and prev[7] & 1:
                send_now = True
                coil_write = prev
            if is_trigger(fr.data) and decoder.complete:
                key = status_key(decoder)
                # Before sending print every cycle; afterwards only changes, to keep 4 minutes readable.
                if sent_at is None or key != last_key:
                    print(status_line(fr.ts, decoder), flush=True)
                last_key = key
            prev = fr.data
        if sent_at is not None:
            if now - sent_at > WATCH_AFTER_POWEROFF:
                break
            continue
        if now > give_up:
            print("No suitable gap found; nothing was sent.", file=sys.stderr)
            return 1
        if not send_now:
            continue
        payload = with_power_off(coil_write)
        time.sleep(SEND_DELAY)
        if ser.in_waiting:
            continue
        t_send = time.time()
        ser.write(payload)
        ser.flush()
        sent_at = time.monotonic()
        log.write({"type": "tx", "ts": round(t_send, 6), "len": len(payload), "hex": payload.hex(" ")})
        print(f"  {clock(t_send)}  SENT power off: {payload.hex(' ')}  (watching {WATCH_AFTER_POWEROFF:g} s, "
              f"printing changes only)", flush=True)
    print("Done; nothing more was sent.")
    return 0


HOLDON_LIMIT = 420.0


def with_power_on(coil_write: bytes) -> bytes:
    """The display's FC15 write with coil 0 (power) set and the CRC recomputed."""
    body = coil_write[:7] + bytes([coil_write[7] | 1]) + coil_write[8:-2]
    return body + ALGORITHMS["crc16-modbus"][1](body).to_bytes(2, "little")


def cmd_holdon(args, ser, log, framer) -> int:
    """Keeps power on against a display set to off; prints status changes."""
    from .protocol import Decoder
    decoder = Decoder()
    prev: bytes = b""
    display_writes = sends = 0
    started = time.monotonic()
    stop_at = started + min(args.seconds, HOLDON_LIMIT)
    stopped_at: float | None = None
    reason = "time is up"
    last_key = None
    last_print = 0.0
    print(f"Holding power on for {min(args.seconds, HOLDON_LIMIT):g} s against the display's off. "
          f"Ctrl-C stops sending.", flush=True)
    try:
        while True:
            data = ser.read(ser.in_waiting or 1)
            now = time.monotonic()
            frames = framer.feed(data, time.time(), now) if data else framer.poll(now)
            send_now = False
            for fr in frames:
                log.write(fr.record())
                decoder.feed(fr.data)
                if is_display_coil_write(fr.data) and not fr.data[7] & 1:
                    display_writes += 1
                # Only the pump's ack to a display write with power *off* triggers a send,
                # so our own "on" write could never trigger another one.
                if fr.data == COIL_ACK and is_display_coil_write(prev) and not prev[7] & 1:
                    send_now = True
                    coil_write = prev
                if is_trigger(fr.data) and decoder.complete:
                    key = status_key(decoder)
                    if key != last_key or now - last_print > 30:
                        print(f"{status_line(fr.ts, decoder)}  sent {sends}/{display_writes}", flush=True)
                        last_key, last_print = key, now
                    if stopped_at is None and decoder.state()["error_code"]:
                        stopped_at, reason = now, f"error code {decoder.state()['error_code']} reported"
                prev = fr.data
            if stopped_at is None and now >= stop_at:
                stopped_at = now
            if stopped_at is not None:
                if now - stopped_at > LISTEN_AFTER_HOLD:
                    break
                continue
            if not send_now:
                continue
            payload = with_power_on(coil_write)
            time.sleep(SEND_DELAY)
            if ser.in_waiting:
                continue
            t_send = time.time()
            ser.write(payload)
            ser.flush()
            sends += 1
            log.write({"type": "tx", "ts": round(t_send, 6), "len": len(payload), "hex": payload.hex(" ")})
    except KeyboardInterrupt:
        reason = "interrupted"
    print(f"Stopped sending ({reason}): {sends} 'on' writes for {display_writes} display 'off' writes; "
          f"listened {LISTEN_AFTER_HOLD:g} s more.", flush=True)
    return 0


def cmd_hold(args, ser, log, framer) -> int:
    """Re-sends the setpoint after each display write; one status line per cycle."""
    from .protocol import Decoder
    decoder = Decoder()
    ours = round(args.value * 10).to_bytes(2, "big")
    prev: bytes = b""
    last_write: bytes | None = None
    sends = 0
    started = time.monotonic()
    stop_at = started + min(args.seconds, HOLD_LIMIT)
    stopped_at: float | None = None
    reason = "time is up"
    print(f"Holding {args.value} °C for {min(args.seconds, HOLD_LIMIT):g} s. Ctrl-C stops sending.", flush=True)
    print("  time        sends  setpoint(display)  compressor  run  error  DI", flush=True)
    try:
        while True:
            data = ser.read(ser.in_waiting or 1)
            now = time.monotonic()
            frames = framer.feed(data, time.time(), now) if data else framer.poll(now)
            send_now = False
            for fr in frames:
                log.write(fr.record())
                decoder.feed(fr.data)
                if is_display_write(fr.data):
                    last_write = fr.data
                # Only the pump's ack to a *display* write triggers a send. Our own write
                # is not received back, and if it ever were, its setpoint marks it as ours.
                if fr.data == WRITE_ACK and is_display_write(prev) and prev[7:9] != ours:
                    send_now = True
                if is_trigger(fr.data) and decoder.complete:
                    s = decoder.state()
                    print(f"  {clock(fr.ts)}  {sends:>5}  {s['setpoint']:>17}  {s['compressor_freq']:>7} Hz"
                          f"  {s['run_state']:>3}  {s['error_code']:>5}  {s['discrete_inputs']}", flush=True)
                    if stopped_at is None and s["error_code"]:
                        stopped_at, reason = now, f"error code {s['error_code']} reported"
                prev = fr.data
            if stopped_at is None and now >= stop_at:
                stopped_at = now
            if stopped_at is not None:
                if now - stopped_at > LISTEN_AFTER_HOLD:
                    break
                continue
            if not (send_now and last_write):
                continue
            payload = with_setpoint(last_write, args.value, args.max_change)
            time.sleep(SEND_DELAY)
            if ser.in_waiting:
                continue
            t_send = time.time()
            ser.write(payload)
            ser.flush()
            sends += 1
            log.write({"type": "tx", "ts": round(t_send, 6), "len": len(payload), "hex": payload.hex(" ")})
    except KeyboardInterrupt:
        reason = "interrupted"
    except ValueError as e:
        reason = f"refused: {e}"
    print(f"Stopped sending ({reason}) after {sends} writes; listened {LISTEN_AFTER_HOLD:g} s more.", flush=True)
    return 0


def cmd_inject(args) -> int:
    if args.step in ("setpoint", "hold") and args.value is None:
        print(f"The {args.step} step needs --value.", file=sys.stderr)
        return 1
    baud, fmt = 9600, "8N1"
    framer = Framer(frame_gap(baud, fmt, 3.5, 2.0), char_time(baud, fmt))
    log = RotatingJsonl(Path(args.out_dir), prefix="inject",
                        header={"device": args.device, "baud": baud, "format": fmt, "step": args.step})
    try:
        ser = serial.Serial(args.device, baud, timeout=0.002, exclusive=True)
    except serial.SerialException as e:
        print(f"Cannot open the port ({e}). Stop the capture service first.", file=sys.stderr)
        log.close()
        return 1
    ser.set_low_latency_mode(True)
    ser.reset_input_buffer()
    if args.step in ("hold", "poweroff", "holdon"):
        try:
            return {"hold": cmd_hold, "poweroff": cmd_poweroff, "holdon": cmd_holdon}[args.step](args, ser, log, framer)
        finally:
            ser.close()
            log.close()
            print(f"Logged to {log.path}")
    recent = collections.deque(maxlen=8)
    last_write: bytes | None = None
    sent_at: float | None = None
    give_up = time.monotonic() + args.timeout
    try:
        while True:
            data = ser.read(ser.in_waiting or 1)
            now = time.monotonic()
            frames = framer.feed(data, time.time(), now) if data else framer.poll(now)
            for fr in frames:
                log.write(fr.record())
                if is_display_write(fr.data):
                    last_write = fr.data
                if sent_at is None:
                    recent.append(fr)
                else:
                    print(f"{clock(fr.ts)}      {fr.data.hex(' ')}", flush=True)
            if sent_at is not None:
                if now - sent_at > LISTEN_AFTER:
                    break
                continue
            if now > give_up:
                print("No suitable gap found; nothing was sent.", file=sys.stderr)
                return 1
            if not (frames and is_trigger(frames[-1].data)):
                continue
            if args.step == "read":
                payload = READ_INPUTS
            elif last_write is None:
                continue  # noop/setpoint need one display write seen first
            elif args.step == "noop":
                payload = last_write
            else:
                try:
                    payload = with_setpoint(last_write, args.value, args.max_change)
                except ValueError as e:
                    print(f"Refusing: {e}. Nothing was sent.", file=sys.stderr)
                    return 1
            time.sleep(SEND_DELAY)
            if ser.in_waiting:
                continue  # unexpected traffic in the gap: try the next cycle
            for fr in recent:
                print(f"{clock(fr.ts)}      {fr.data.hex(' ')}")
            t_send = time.time()
            ser.write(payload)
            ser.flush()  # returns once the bytes have left the UART
            sent_at = time.monotonic()
            log.write({"type": "tx", "ts": round(t_send, 6), "len": len(payload), "hex": payload.hex(" ")})
            print(f"{clock(t_send)} SENT {payload.hex(' ')}", flush=True)
    finally:
        for fr in framer.flush():
            log.write(fr.record())
        ser.close()
        log.close()
    print(f"Logged to {log.path}")
    return 0


def add_command(sub) -> None:
    p = sub.add_parser("inject", help="TRANSMIT one approved test frame on the bus (stop the capture service first)")
    p.add_argument("step", choices=["read", "noop", "setpoint", "hold", "poweroff", "holdon"])
    p.add_argument("--value", type=float, help="setpoint in °C for the setpoint/hold steps")
    p.add_argument("--max-change", type=float, default=MAX_SETPOINT_CHANGE,
                   help=f"refuse setpoints further than this from the display's (default {MAX_SETPOINT_CHANGE})")
    p.add_argument("--seconds", type=float, default=60.0, help=f"hold duration (max {HOLD_LIMIT:g})")
    p.add_argument("--device", default=DEFAULT_DEVICE)
    p.add_argument("--out-dir", default=str(DEFAULT_DIR))
    p.add_argument("--timeout", type=float, default=10.0, help="give up if no gap is found within this time")
    p.set_defaults(func=cmd_inject)
