import queue
import tempfile
import threading
import time
import unittest
from argparse import Namespace

from hpbus import master
from hpbus.controller import MIN_OFF_TIME, NO_CONTACT_OFF, Controller, Policy
from tests.test_master import DISPLAY_OFF, DISPLAY_ON, FakeBus, NullLog


class PolicyRules(unittest.TestCase):
    def test_starts_off_and_switches_on_when_asked(self):
        p = Policy()
        self.assertFalse(p.power)
        self.assertIsNone(p.command("mode", "heat", now=0))
        self.assertTrue(p.power)

    def test_off_is_immediate_and_on_waits_for_the_minimum_off_time(self):
        p = Policy()
        p.command("mode", "heat", now=0)
        p.command("mode", "off", now=100)
        self.assertFalse(p.power)
        p.command("mode", "heat", now=160)
        self.assertEqual((p.power, p.pending_on), (False, True))
        p.tick(now=100 + MIN_OFF_TIME - 1, contact=True, error_code=0)
        self.assertFalse(p.power)
        p.tick(now=100 + MIN_OFF_TIME, contact=True, error_code=0)
        self.assertEqual((p.power, p.pending_on), (True, False))

    def test_switches_off_after_losing_home_assistant_and_stays_off(self):
        p = Policy()
        p.command("power", "ON", now=0)
        p.tick(now=10, contact=False, error_code=0)
        p.tick(now=10 + NO_CONTACT_OFF - 1, contact=False, error_code=0)
        self.assertTrue(p.power)
        p.tick(now=10 + NO_CONTACT_OFF, contact=False, error_code=0)
        self.assertFalse(p.power)
        self.assertIn("no contact", p.safety)
        p.tick(now=20 + NO_CONTACT_OFF, contact=True, error_code=0)
        self.assertFalse(p.power)

    def test_short_contact_loss_changes_nothing(self):
        p = Policy()
        p.command("power", "ON", now=0)
        p.tick(now=10, contact=False, error_code=0)
        p.tick(now=600, contact=True, error_code=0)
        p.tick(now=700, contact=False, error_code=0)
        p.tick(now=700 + NO_CONTACT_OFF - 1, contact=False, error_code=0)
        self.assertTrue(p.power)

    def test_error_code_locks_out_until_switched_on_again(self):
        p = Policy()
        p.command("power", "ON", now=0)
        for t in (1, 2):
            p.tick(now=t, contact=True, error_code=9)
        self.assertTrue(p.power)
        p.tick(now=3, contact=True, error_code=9)
        self.assertEqual((p.power, p.lockout), (False, True))
        p.command("power", "ON", now=3 + MIN_OFF_TIME)
        self.assertEqual((p.power, p.lockout), (True, False))

    def test_comm_loss_code_is_ignored(self):
        p = Policy()
        p.command("power", "ON", now=0)
        for t in range(10):
            p.tick(now=t, contact=True, error_code=12)
        self.assertTrue(p.power)

    def test_refuses_bad_values(self):
        p = Policy()
        self.assertIsNotNone(p.command("setpoint", "40", now=0))
        self.assertIsNotNone(p.command("setpoint", "warm", now=0))
        self.assertIsNotNone(p.command("preset", "Turbo", now=0))
        self.assertIsNotNone(p.command("mode", "cool", now=0))
        self.assertIsNone(p.command("setpoint", "28.5", now=0))
        self.assertIsNone(p.command("preset", "Powerful", now=0))
        self.assertEqual((p.setpoint, p.preset, p.power), (28.5, "Powerful", False))

    def test_take_over_switches_off(self):
        p = Policy()
        p.command("power", "ON", now=0)
        p.take_over(now=50)
        self.assertEqual((p.power, p.last_off), (False, 50))


class FakePublisher:
    def __init__(self):
        self.commands = queue.SimpleQueue()
        self.connected, self.ha_online = True, True
        self.states = []

    def set_available(self, available):
        pass

    def update(self, state, now=None):
        self.states.append(dict(state))


class FakeInbox:
    def drain(self):
        return []


class ControllerAsMaster(unittest.TestCase):
    def make(self, bus):
        self.tmp = tempfile.TemporaryDirectory()
        args = Namespace(out_dir=self.tmp.name)
        self.pub = FakePublisher()
        return Controller(args, bus, NullLog(), self.pub, FakeInbox())

    def tearDown(self):
        self.tmp.cleanup()

    def run_for(self, controller, seconds, during=None):
        thread = threading.Thread(target=controller.run_master)
        thread.start()
        if during:
            during()
        time.sleep(seconds)
        controller.stop.set()
        thread.join(timeout=5)

    def test_takes_over_with_power_off_then_follows_home_assistant(self):
        bus = FakeBus()
        c = self.make(bus)

        def switch_on_after_two_cycles():
            time.sleep(2.2)
            c.pub.commands.put(("mode", "heat"))
            c.pub.commands.put(("setpoint", "29"))

        self.run_for(c, 2.0, switch_on_after_two_cycles)
        coil_writes = [w for w in bus.written if w.startswith("02 0f")]
        self.assertEqual(coil_writes[0], DISPLAY_OFF)
        self.assertEqual(coil_writes[-1], DISPLAY_ON)
        self.assertEqual(c.role, "pi")
        last = self.pub.states[-1]
        self.assertEqual((last["power"], last["setpoint"], last["controller"]), (True, 29.0, "pi"))

    def test_steps_back_when_the_display_reappears(self):
        bus = FakeBus(foreign_after=6)
        c = self.make(bus)
        thread = threading.Thread(target=c.run_master)
        thread.start()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())          # run_master returned by itself
        self.assertEqual(c.role, "display")
        self.assertLessEqual(len(bus.written), 7)    # nothing sent after the foreign request


class GarbageIsNotAMaster(unittest.TestCase):
    def test_garbled_bytes_do_not_count_as_another_master(self):
        self.assertFalse(master.looks_like_request(bytes.fromhex("02 0f 00 00 00 10 02 05 00 f5 81")))  # bad CRC
        self.assertFalse(master.looks_like_request(bytes.fromhex("02 0f 00 00 00 10 54 34")))  # pump echo
        self.assertTrue(master.looks_like_request(bytes.fromhex(DISPLAY_ON)))


if __name__ == "__main__":
    unittest.main()
