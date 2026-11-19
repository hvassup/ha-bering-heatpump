import json
import unittest

from hpbus.protocol import Decoder, crc_ok

# Real frames captured 2026-10-29 20:36 (power on, 27.0 °C, Silent, compressor at 18 Hz).
CYCLE = [
    "02 0f 00 00 00 10 02 05 00 f5 80",
    "02 0f 00 00 00 10 54 34",
    "02 10 00 00 00 0a 14 01 0e 00 c8 01 18 00 00 00 00 00 00 00 00 00 32 01 5e 01 f4 71 98",
    "02 10 00 00 00 0a 40 3d",
    "02 02 00 00 00 30 78 2d",
    "02 02 06 00 00 00 00 00 2b b4 56",
    "02 04 00 00 00 11 30 35",
    "02 04 22 00 ff 01 01 00 be 00 00 00 9a 01 19 00 78 00 12 00 01 01 2c 00 01 00 00 01 9a 00 3c 00 1c 00 00 05 22 f9 f3",
]


def decoded(frames=CYCLE) -> Decoder:
    d = Decoder()
    for f in frames:
        d.feed(bytes.fromhex(f))
    return d


class Protocol(unittest.TestCase):
    def test_real_cycle(self):
        d = decoded()
        self.assertTrue(d.complete)
        s = d.state()
        expected = {
            "power": True, "setpoint": 27.0, "preset": "Silent", "inlet_temp": 25.5, "outlet_temp": 25.7,
            "ambient_temp": 19.0, "error_code": 0, "problem": False, "no_flow": False, "coil_temp": 15.4,
            "discharge_temp": 28.1, "eev_steps": 120, "compressor_freq": 18, "compressor_current": 1,
            "estimated_power": 230,
            "fan_speed": 300, "run_state": 1, "freq_limit": 0, "compressor_running": True,
            "water_pump": True, "action": "heating", "hr8": 350, "ir12": 410, "ir16": 1314,
        }
        self.assertEqual({k: s[k] for k in expected}, expected)

    def test_rejects_bad_crc_and_fragments(self):
        d = Decoder()
        good = bytes.fromhex(CYCLE[7])
        self.assertFalse(d.feed(good[:-1] + bytes([good[-1] ^ 1])))
        self.assertFalse(d.feed(good[:20]))
        self.assertFalse(d.feed(good + bytes.fromhex(CYCLE[0])))  # two frames merged
        self.assertIsNone(d.registers)
        self.assertTrue(crc_ok(good))

    def test_flow_fault_and_negative_temperature(self):
        frame = bytearray(bytes.fromhex(CYCLE[7])[:-2])
        frame[3:5] = (0xFFEC).to_bytes(2, "big")   # IR0 = -2.0 °C
        frame[9:11] = (9).to_bytes(2, "big")       # IR3 = 9
        from hpbus.checksums import ALGORITHMS
        frame += ALGORITHMS["crc16-modbus"][1](bytes(frame)).to_bytes(2, "little")
        s = decoded(CYCLE[:7] + [bytes(frame).hex(" ")]).state()
        self.assertEqual((s["inlet_temp"], s["error_code"], s["problem"], s["no_flow"]), (-2.0, 9, True, True))


class Publisher(unittest.TestCase):
    def setUp(self):
        from hpbus import mqtt
        # Port 1 on localhost refuses connections; nothing reaches a real broker.
        self.pub = mqtt.Publisher("127.0.0.1", 1, interval=10)
        self.sent = []
        self.pub._client.publish = lambda topic, payload=None, qos=0, retain=False: self.sent.append((topic, payload))

    def tearDown(self):
        self.pub._client.loop_stop()

    def test_rate_limits_routine_changes_but_not_key_ones(self):
        s = decoded().state()
        self.pub.update(s, now=100)
        self.pub.update({**s, "inlet_temp": 25.6}, now=101)          # routine: held back
        self.pub.update({**s, "inlet_temp": 25.6}, now=102)          # nothing new
        self.pub.update({**s, "inlet_temp": 25.6, "power": False}, now=103)  # key change: goes out
        self.pub.update({**s, "inlet_temp": 25.7, "power": False}, now=113.5)  # interval passed
        states = [json.loads(p) for t, p in self.sent if t == "hpbus/state"]
        self.assertEqual([(x["inlet_temp"], x["power"]) for x in states], [(25.5, True), (25.6, False), (25.7, False)])

    def test_discovery_covers_every_state_field(self):
        configs = dict(self.pub.discovery())
        keys = {c["unique_id"].removeprefix("hpbus_") for c in configs.values()}
        state_keys = set(decoded().state()) - {"action"}  # action feeds the climate entity
        self.assertEqual(state_keys - keys, set())
        climate = configs["homeassistant/climate/hpbus/climate/config"]
        self.assertNotIn("mode_command_topic", climate)  # read-only
        # Home Assistant rejects preset_modes without a preset command topic.
        self.assertFalse(any(k.startswith("preset_mode") for k in climate))
        self.assertTrue(all(c["availability_topic"] == "hpbus/status" for c in configs.values()))


if __name__ == "__main__":
    unittest.main()
