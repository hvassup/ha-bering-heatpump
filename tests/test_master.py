import time
import unittest

from hpbus import master
from hpbus.protocol import Decoder

# Captured display frames, 2026-10-29.
DISPLAY_ON = "02 0f 00 00 00 10 02 05 00 f5 80"
DISPLAY_OFF = "02 0f 00 00 00 10 02 04 00 f4 10"
DISPLAY_SETTINGS = "02 10 00 00 00 0a 14 01 0e 00 c8 01 18 00 00 00 00 00 00 00 00 00 32 01 5e 01 f4 71 98"
PUMP_REPLIES = {
    "02 0f": "02 0f 00 00 00 10 54 34",
    "02 10": "02 10 00 00 00 0a 40 3d",
    "02 02": "02 02 06 00 00 00 00 00 2b b4 56",
    "02 04": "02 04 22 00 ff 01 01 00 be 00 00 00 9a 01 19 00 78 00 12 00 01 01 2c 00 01 00 00 01 9a 00 3c 00 1c 00 00 05 22 f9 f3",
}


class FakeBus:
    """A pump that answers 10 ms after each request; optionally silent or with a foreign frame."""

    def __init__(self, answer=True, foreign_after=None):
        self.answer, self.foreign_after = answer, foreign_after
        self.queue = []          # (available_at, bytes)
        self.written = []

    @property
    def in_waiting(self):
        return sum(len(b) for t, b in self.queue if t <= time.monotonic())

    def read(self, n):
        now = time.monotonic()
        ready = [q for q in self.queue if q[0] <= now]
        if not ready:
            time.sleep(0.002)
            return b""
        self.queue.remove(ready[0])
        return ready[0][1]

    def write(self, data):
        self.written.append(data.hex(" "))
        if self.answer:
            self.queue.append((time.monotonic() + 0.010, bytes.fromhex(PUMP_REPLIES[data[:2].hex(" ")])))
        if self.foreign_after is not None and len(self.written) == self.foreign_after:
            self.queue.append((time.monotonic() + 0.060, bytes.fromhex(DISPLAY_ON)))

    def flush(self):
        pass


class NullLog:
    def write(self, record):
        pass


class Frames(unittest.TestCase):
    def test_requests_match_the_display_byte_for_byte(self):
        self.assertEqual(master.coil_write(True).hex(" "), DISPLAY_ON)
        self.assertEqual(master.coil_write(False).hex(" "), DISPLAY_OFF)
        self.assertEqual(master.holding_write(27.0, "Silent").hex(" "), DISPLAY_SETTINGS)

    def test_setpoint_and_preset_go_into_hr0_and_hr6(self):
        d = Decoder()
        d.feed(master.holding_write(28.5, "Powerful"))
        self.assertEqual((d.holding[0], d.holding[6]), (285, 2))
        with self.assertRaises(ValueError):
            master.holding_write(50, "Smart")


class MasterLogic(unittest.TestCase):
    def run_cycle(self, bus):
        m = master.Master(bus, NullLog(), Decoder())
        for request in (master.coil_write(True), master.holding_write(27, "Silent"),
                        master.READ_INPUTS, master.READ_REGISTERS):
            m.transact(request)
            m.quiet_until(time.monotonic() + 0.05)
        return m

    def test_normal_cycle_decodes_state(self):
        m = self.run_cycle(FakeBus())
        s = m.decoder.state()
        self.assertEqual((m.misses, s["power"], s["setpoint"], s["inlet_temp"]), (0, True, 27.0, 25.5))

    def test_foreign_request_stops_the_master(self):
        with self.assertRaises(master.ForeignTraffic):
            self.run_cycle(FakeBus(foreign_after=2))

    def test_missing_replies_are_counted(self):
        m = self.run_cycle(FakeBus(answer=False))
        self.assertEqual(m.misses, 4)


if __name__ == "__main__":
    unittest.main()
