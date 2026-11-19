"""The controller service: Home Assistant <-> MQTT <-> Pi <-> RS485 <-> heat pump.

Roles, chosen from what is on the bus:
  display  the display is plugged in and polling: listen and publish only
           (Home Assistant's controls have no effect)
  pi       the bus has been quiet for TAKEOVER_QUIET s (display unplugged):
           the Pi polls the pump like the display and applies Home Assistant's
           commands. It always takes over with the heater off.
A request the Pi did not send means the display is back: the Pi goes silent
at once and returns to listening.

Safety (Policy):
- off after every start and every takeover, until Home Assistant says on;
- off after NO_CONTACT_OFF s without the broker or with Home Assistant
  reporting itself offline; stays off until switched on again;
- off and locked out after FAULT_READS consecutive reads of an error code
  (except 12, the pump's own comm-loss code); a new "on" clears the lockout;
- "on" waits until MIN_OFF_TIME s after the last switch-off; "off" is always
  applied at once;
- setpoint 15-35 °C, presets Silent/Smart/Powerful; anything else is refused.
If this program dies or hangs (systemd's watchdog kills it), the bus goes
quiet and the pump stops by itself within 30 s (measured 2026-10-30).
"""
from __future__ import annotations

import json
import math
import os
import signal
import socket
import sys
import threading
import time
from collections import Counter
from pathlib import Path

import serial

from .capture import DEFAULT_DIR, STATS_INTERVAL, NoteInbox, clock, socket_path
from .master import (CYCLE, OFFSETS, READ_INPUTS, READ_REGISTERS, SETPOINT_RANGE, ForeignTraffic, Master,
                     coil_write, holding_write)
from .protocol import PRESETS, Decoder
from .serialio import DEFAULT_DEVICE
from .store import RotatingJsonl

TAKEOVER_QUIET = 10.0
NO_CONTACT_OFF = 15 * 60.0
MIN_OFF_TIME = 5 * 60.0
FAULT_READS = 3
COMM_LOSS_CODE = 12
STALE_AFTER = 15.0
STATE_FILE = "controller-state.json"


def sd_notify(message: str) -> None:
    """Minimal systemd notification (READY=1, WATCHDOG=1); a no-op outside systemd."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        try:
            s.sendto(message.encode(), address)
        except OSError:
            pass


class Policy:
    """What the Pi commands, given Home Assistant's requests and the pump's state."""

    def __init__(self, setpoint: float = 27.0, preset: str = "Silent"):
        self.power = False
        self.setpoint, self.preset = setpoint, preset
        self.pending_on = False
        self.lockout = False
        self.safety = "started: heater off until switched on in Home Assistant"
        self.last_off = -math.inf
        self.no_contact_since: float | None = None
        self.fault_reads = 0

    def _off(self, reason: str, now: float) -> None:
        if self.power:
            self.last_off = now
        self.power = self.pending_on = False
        self.safety = reason

    def take_over(self, now: float) -> None:
        self._off("took over the bus: heater off until switched on in Home Assistant", now)

    def command(self, name: str, value: str, now: float) -> str | None:
        """Applies one command; returns why it was refused, or None."""
        if name in ("mode", "power"):
            on = value.lower() in ("heat", "on")
            if not on and value.lower() not in ("off",):
                return f"unknown {name} {value!r}"
            if not on:
                self._off("switched off from Home Assistant", now)
            else:
                self.lockout = False
                self.pending_on = True
                self.safety = ""
                self._apply_pending(now)
            return None
        if name == "setpoint":
            try:
                celsius = float(value)
            except ValueError:
                return f"setpoint {value!r} is not a number"
            if not SETPOINT_RANGE[0] <= celsius <= SETPOINT_RANGE[1]:
                return f"setpoint {celsius} outside {SETPOINT_RANGE[0]:g}-{SETPOINT_RANGE[1]:g} °C"
            self.setpoint = round(celsius * 10) / 10
            return None
        if name == "preset":
            if value not in PRESETS.values():
                return f"unknown preset {value!r}"
            self.preset = value
            return None
        return f"unknown command {name!r}"

    def _apply_pending(self, now: float) -> None:
        if not self.pending_on:
            return
        wait = self.last_off + MIN_OFF_TIME - now
        if wait > 0:
            self.safety = f"on in {wait / 60:.0f} min (minimum off time)"
            return
        self.pending_on = False
        self.power = True
        self.safety = ""

    def tick(self, now: float, contact: bool, error_code: int | None) -> None:
        self._apply_pending(now)
        if contact:
            self.no_contact_since = None
        else:
            if self.no_contact_since is None:
                self.no_contact_since = now
            if (self.power or self.pending_on) and now - self.no_contact_since >= NO_CONTACT_OFF:
                self._off(f"off: no contact with Home Assistant for {NO_CONTACT_OFF / 60:.0f} min", now)
        if error_code and error_code != COMM_LOSS_CODE and self.power:
            self.fault_reads += 1
            if self.fault_reads >= FAULT_READS:
                self._off(f"off: error code {error_code}; switch on again in Home Assistant to retry", now)
                self.lockout = True
        else:
            self.fault_reads = 0

    def state(self) -> dict:
        return {"pending_on": self.pending_on, "lockout": self.lockout, "safety": self.safety}


class Controller:
    def __init__(self, args, ser, log, publisher, inbox):
        self.args, self.ser, self.log, self.pub, self.inbox = args, ser, log, publisher, inbox
        self.decoder = Decoder()
        self.master = Master(ser, log, self.decoder)
        self.state_path = Path(args.out_dir) / STATE_FILE
        self.policy = Policy(**self._load_settings())
        self.role = "none"
        self.last_traffic = time.monotonic()
        self.last_valid: float | None = None
        self.stats: Counter = Counter()
        self.next_stats = time.monotonic() + STATS_INTERVAL
        self.next_tick = 0.0  # once-a-second work while listening
        self.stop = threading.Event()

    # ---- settings that survive restarts (never power: that always starts off)

    def _load_settings(self) -> dict:
        try:
            saved = json.loads(self.state_path.read_text())
            setpoint, preset = float(saved["setpoint"]), saved["preset"]
            if SETPOINT_RANGE[0] <= setpoint <= SETPOINT_RANGE[1] and preset in PRESETS.values():
                return {"setpoint": setpoint, "preset": preset}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return {}

    def _save_settings(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"setpoint": self.policy.setpoint, "preset": self.policy.preset}))
        tmp.replace(self.state_path)

    # ---- shared helpers

    def _contact(self) -> bool:
        return self.pub.connected and self.pub.ha_online

    def _publish(self, now: float) -> None:
        if self.last_valid is not None and now - self.last_valid > STALE_AFTER:
            self._guard(lambda: self.pub.set_available(False))
        if not self.decoder.complete:
            return
        state = {**self.decoder.state(), **self.policy.state(), "controller": self.role,
                 "ha_contact": self._contact()}
        self._guard(lambda: (self.pub.set_available(True), self.pub.update(state, now)))

    def _guard(self, action) -> None:
        try:
            action()
        except Exception as e:  # MQTT trouble must never stop bus handling
            print(f"mqtt: {e!r}", file=sys.stderr, flush=True)

    def _commands(self, now: float) -> None:
        while not self.pub.commands.empty():
            name, value = self.pub.commands.get()
            if self.role != "pi":
                print(f"command {name}={value} ignored: the display is in control", flush=True)
                continue
            refused = self.policy.command(name, value, now)
            print(f"command {name}={value}" + (f" refused: {refused}" if refused else ""), flush=True)
            if not refused and name in ("setpoint", "preset"):
                self._save_settings()

    def _housekeeping(self, now: float) -> None:
        for note in self.inbox.drain():
            self.log.write(note)
        if now >= self.next_stats:
            self.log.write({"type": "stats", "ts": round(time.time(), 6), "interval_s": STATS_INTERVAL,
                            "role": self.role, **self.stats})
            self.stats.clear()
            self.next_stats += STATS_INTERVAL
        sd_notify("WATCHDOG=1")

    def _set_role(self, role: str, why: str) -> None:
        if role != self.role:
            self.role = role
            print(f"{clock(time.time())} role: {role} ({why})", flush=True)
            self.log.write({"type": "role", "ts": round(time.time(), 6), "role": role, "why": why})

    # ---- listening (display in control, or nobody)

    def listen(self) -> None:
        framer = self.master.framer
        while not self.stop.is_set():
            data = self.ser.read(self.ser.in_waiting or 1)
            now = time.monotonic()
            for fr in (framer.feed(data, time.time(), now) if data else framer.poll(now)):
                self.log.write(fr.record())
                self.stats["frames"] += 1
                self.last_traffic = now
                if self.decoder.feed(fr.data):
                    self.last_valid = now
                    self._set_role("display", "another master is polling")
            # The read above returns every ~2 ms; the rest only needs doing once a second.
            if now >= self.next_tick:
                self.next_tick = now + 1.0
                self._commands(now)
                self._publish(now)
                self._housekeeping(now)
            if now - self.last_traffic >= TAKEOVER_QUIET:
                return  # nobody is polling: take over

    # ---- master (display unplugged)

    def run_master(self) -> None:
        now = time.monotonic()
        self.policy.take_over(now)
        self.decoder = self.master.decoder = Decoder()  # forget the display's state
        self._set_role("pi", f"bus quiet for {TAKEOVER_QUIET:g} s")
        cycle_start = now
        try:
            while not self.stop.is_set():
                requests = [coil_write(self.policy.power), holding_write(self.policy.setpoint, self.policy.preset),
                            READ_INPUTS, READ_REGISTERS]
                for offset, request in zip(OFFSETS, requests):
                    self.master.quiet_until(cycle_start + offset)
                    if self.master.transact(request):
                        self.last_valid = time.monotonic()
                        self.stats["replies"] += 1
                    else:
                        self.stats["missed"] += 1
                now = time.monotonic()
                self._commands(now)
                error = self.decoder.registers[3] if self.decoder.registers else None
                self.policy.tick(now, self._contact(), error)
                self._publish(now)
                self._housekeeping(now)
                cycle_start += CYCLE
                if cycle_start < time.monotonic():  # fell behind (e.g. a slow SD write): resync
                    cycle_start = time.monotonic()
        except ForeignTraffic as e:
            self.last_traffic = time.monotonic()
            self._set_role("display", f"heard a request we did not send: {e.args[0].hex(' ')}")
            self.decoder = self.master.decoder = Decoder()

    def shutdown(self) -> None:
        """On a clean stop as master, switch the pump off explicitly (it would stop anyway)."""
        if self.role == "pi":
            try:
                self.master.transact(coil_write(False))
            except (ForeignTraffic, serial.SerialException):
                pass

    def run(self) -> None:
        sd_notify("READY=1")
        print(f"Listening for {TAKEOVER_QUIET:g} s before deciding who controls the bus...", flush=True)
        while not self.stop.is_set():
            self.listen()
            if not self.stop.is_set():
                self.run_master()


def cmd_serve(args) -> int:
    from . import mqtt
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    publisher = mqtt.Publisher(args.mqtt_host, args.mqtt_port, args.mqtt_user, os.environ.get("HPBUS_MQTT_PASSWORD"),
                               interval=args.mqtt_interval, controllable=True)
    ser = serial.Serial(args.device, 9600, timeout=0.002, exclusive=True)
    ser.set_low_latency_mode(True)
    ser.reset_input_buffer()
    log = RotatingJsonl(out, max_bytes=args.max_file_mb * 1_000_000, keep_bytes=args.keep_mb * 1_000_000,
                        header={"device": args.device, "baud": 9600, "format": "8N1", "service": "controller"})
    with NoteInbox(socket_path(out)) as inbox:
        controller = Controller(args, ser, log, publisher, inbox)
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: controller.stop.set())
        try:
            controller.run()
        finally:
            controller.shutdown()
            ser.close()
            log.close()
            publisher.close()
    return 0


def add_command(sub) -> None:
    p = sub.add_parser("serve", help="controller service: listen while the display controls the pump, "
                                     "TRANSMIT as master when it is unplugged")
    p.add_argument("--device", default=DEFAULT_DEVICE)
    p.add_argument("--out-dir", default=str(DEFAULT_DIR))
    p.add_argument("--max-file-mb", type=int, default=20)
    p.add_argument("--keep-mb", type=int, default=2000)
    p.add_argument("--mqtt-host", required=True)
    p.add_argument("--mqtt-port", type=int, default=1883)
    p.add_argument("--mqtt-user", default=os.environ.get("HPBUS_MQTT_USER"))
    p.add_argument("--mqtt-interval", type=float, default=10.0)
    p.set_defaults(func=cmd_serve)
