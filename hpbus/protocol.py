"""Decodes the display <-> heat pump Modbus RTU cycle into heat pump state.

See PROTOCOL.md. Each frame is recognised by its own shape, so requests and
responses need no pairing; frames with a bad CRC (split or merged by the
framer) are ignored.
"""
from __future__ import annotations

from .checksums import ALGORITHMS

SLAVE = 2
PRESETS = {0: "Silent", 1: "Smart", 2: "Powerful"}
ERROR_NO_FLOW = 9
# Estimated power = IR8 (assumed: supply current in whole amps) x nominal mains voltage.
# Unverified against a meter; resolution is one amp, ~230 W.
SUPPLY_VOLTAGE = 230

_crc16_modbus = ALGORITHMS["crc16-modbus"][1]


def crc_ok(frame: bytes) -> bool:
    return len(frame) >= 4 and _crc16_modbus(frame[:-2]) == int.from_bytes(frame[-2:], "little")


def _words(data: bytes) -> list[int]:
    return [int.from_bytes(data[i:i + 2], "big") for i in range(0, len(data), 2)]


def _signed(word: int) -> int:
    return word - 0x10000 if word & 0x8000 else word


class Decoder:
    """Keeps the latest raw values of the four data blocks and derives named fields."""

    def __init__(self):
        self.coils: int | None = None              # FC15 write, 16 coils
        self.holding: list[int] | None = None      # FC16 write, HR0-HR9
        self.inputs: bytes | None = None           # FC02 response, 48 discrete inputs
        self.registers: list[int] | None = None    # FC04 response, IR0-IR16

    def feed(self, frame: bytes) -> bool:
        """Returns True if the frame was recognised (and the state possibly changed)."""
        if len(frame) < 5 or frame[0] != SLAVE or not crc_ok(frame):
            return False
        fc, n = frame[1], len(frame)
        if fc == 0x0F and n == 11 and frame[2:7] == b"\x00\x00\x00\x10\x02":
            self.coils = frame[7] | frame[8] << 8
        elif fc == 0x10 and n == 29 and frame[2:7] == b"\x00\x00\x00\x0a\x14":
            self.holding = _words(frame[7:27])
        elif fc == 0x02 and n == 11 and frame[2] == 6:
            self.inputs = frame[3:9]
        elif fc == 0x04 and n == 39 and frame[2] == 0x22:
            self.registers = _words(frame[3:37])
        else:
            return False
        return True

    @property
    def complete(self) -> bool:
        """All four blocks have been seen at least once."""
        return None not in (self.coils, self.holding, self.inputs, self.registers)

    def _input(self, n: int) -> bool:
        return bool(self.inputs[n // 8] >> (n % 8) & 1)

    def state(self) -> dict:
        """Named fields for everything received so far (absent blocks are left out)."""
        s: dict = {}
        if self.coils is not None:
            s["power"] = bool(self.coils & 1)
            s["coils"] = f"{self.coils:016b}"
        if self.holding is not None:
            hr = self.holding
            s["setpoint"] = _signed(hr[0]) / 10
            s["preset"] = PRESETS.get(hr[6], f"unknown ({hr[6]})")
            s.update({f"hr{i}": hr[i] for i in (1, 2, 3, 4, 5, 7, 8, 9)})
        if self.inputs is not None:
            s["water_pump"] = self._input(43)
            s["discrete_inputs"] = self.inputs.hex(" ")
        if self.registers is not None:
            ir = self.registers
            s.update({
                "inlet_temp": _signed(ir[0]) / 10,
                "outlet_temp": _signed(ir[1]) / 10,
                "ambient_temp": _signed(ir[2]) / 10,
                "error_code": ir[3],
                "problem": ir[3] != 0,
                "no_flow": ir[3] == ERROR_NO_FLOW,
                "coil_temp": _signed(ir[4]) / 10,
                "discharge_temp": _signed(ir[5]) / 10,
                "eev_steps": ir[6],
                "compressor_freq": ir[7],
                "compressor_current": ir[8],
                "estimated_power": ir[8] * SUPPLY_VOLTAGE,
                "fan_speed": ir[9],
                "run_state": ir[10],  # 0 = stopped; 1 and 2 both seen while running, meaning unclear
                "freq_limit": ir[11],
                "compressor_running": ir[7] > 0,
            })
            s.update({f"ir{i}": ir[i] for i in (12, 13, 14, 15, 16)})
        if "power" in s and "compressor_running" in s:
            s["action"] = "off" if not s["power"] else "heating" if s["compressor_running"] else "idle"
        return s
