import contextlib
import gzip
import io
import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

from hpbus import analyze, checksums
from hpbus.framing import Framer
from hpbus.store import RotatingJsonl

CHECK = b"123456789"


def modbus(frame: bytes) -> bytes:
    return frame + checksums.ALGORITHMS["crc16-modbus"][1](frame).to_bytes(2, "little")


def synthetic_capture(directory: Path, seconds: int = 400, note_at: int = 300) -> None:
    """A display polling a heat pump once a second; power goes off 3 s before the note."""
    log = RotatingJsonl(directory, max_bytes=10_000)
    t0 = 1_800_000_000.0
    for i in range(seconds):
        t = t0 + i
        power = 0 if i >= note_at - 3 else 1
        water = 25 + (i // 120)                 # slow single-byte temperature
        temp10 = 250 + (i // 20)                # 16-bit big-endian temperature x10, crosses 256
        response = modbus(bytes([1, 3, 16, power, 2, 0, 28, 0, water, temp10 >> 8, temp10 & 0xFF] + [0] * 8 + [i & 0xFF]))
        log.write({"type": "frame", "ts": t, "len": 8, "hex": modbus(bytes([1, 3, 0, 0, 0, 8])).hex(" ")})
        log.write({"type": "frame", "ts": t + 0.03, "len": len(response), "hex": response.hex(" "), "gap_ms": 20.0})
        if i == note_at - 3:
            command = modbus(bytes([1, 6, 0, 16, 0, 0]))
            log.write({"type": "frame", "ts": t + 0.5, "len": 8, "hex": command.hex(" "), "gap_ms": 400.0})
    log.write({"type": "note", "ts": t0 + note_at, "text": "pressed power off"})
    log.close()


class Crc(unittest.TestCase):
    def test_check_values(self):
        expected = {
            "crc16-modbus": 0x4B37, "crc16-arc": 0xBB3D, "crc16-usb": 0xB4C8, "crc16-maxim": 0x44C2,
            "crc16-ccitt-false": 0x29B1, "crc16-xmodem": 0x31C3, "crc16-kermit": 0x2189,
            "crc16-x25": 0x906E, "crc8": 0xF4, "crc8-maxim": 0xA1,
        }
        for name, value in expected.items():
            with self.subTest(name):
                self.assertEqual(checksums.ALGORITHMS[name][1](CHECK), value)


class ChecksumSearch(unittest.TestCase):
    def test_finds_modbus_crc(self):
        frames = [modbus(bytes([1, 3, 4, i, i * 3 & 0xFF, 7, 9])) for i in range(30)]
        hit = checksums.best(frames)
        self.assertEqual((hit.algorithm, hit.order, hit.start, hit.trailer, hit.constant, hit.ratio),
                         ("crc16-modbus", "little", 0, 0, 0, 1.0))

    def test_finds_complemented_sum_after_header_with_end_marker(self):
        frames = []
        for i in range(30):
            body = bytes([0xAA, 0x10, i, 40 + i, 3])
            frames.append(body + bytes([(0xFF - sum(body[1:])) & 0xFF, 0x55]))
        hit = checksums.best(frames)
        # For one byte, 0xFF - s and s ^ 0xFF are the same function; either description is right.
        self.assertEqual((hit.algorithm, hit.start, hit.trailer, hit.constant, hit.ratio), ("sum8", 1, 1, 0xFF, 1.0))
        self.assertIn(hit.op, ("xor", "plus"))


class Framing(unittest.TestCase):
    def test_splits_on_silence_only(self):
        ct = 11 / 9600
        framer = Framer(gap=3.5 * ct, char_time=ct)
        out = []
        t = 0.0
        # Request in two USB chunks without a pause between them, then a 20 ms gap and a response.
        for chunk, pause in ((b"\x01\x03\x00\x00", 0), (b"\x00\x08\xaa\xbb", 0), (b"\x01\x03\x02\x00\x10\xcc\xdd", 0.02)):
            t += pause + len(chunk) * ct
            out += framer.feed(chunk, 1000 + t, t)
        out += framer.poll(t + 0.01)
        self.assertEqual([f.data.hex() for f in out], ["010300000008aabb", "01030200 10ccdd".replace(" ", "")])
        self.assertAlmostEqual(out[1].gap_before, 0.02, places=6)


class Store(unittest.TestCase):
    def test_rotates_compresses_and_prunes(self):
        with tempfile.TemporaryDirectory() as d:
            log = RotatingJsonl(Path(d), max_bytes=2_000, keep_bytes=3_000)
            for i in range(2_000):
                log.write({"type": "frame", "ts": i, "hex": "00 11 22 33 44 55 66 77"})
            log.close()
            archives = sorted(Path(d).glob("capture-*.jsonl.gz"))
            self.assertTrue(archives)
            self.assertLessEqual(sum(p.stat().st_size for p in archives), 3_000)
            with gzip.open(archives[-1], "rt") as f:
                self.assertEqual(json.loads(f.readline())["type"], "meta")


class Analysis(unittest.TestCase):
    def test_end_to_end(self):
        with tempfile.TemporaryDirectory() as d:
            synthetic_capture(Path(d))
            args = Namespace(paths=[d], since=None, until=None, key_bytes=2, max_types=12, lead=10, before=30,
                             settle=2, after=30, all=False)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(analyze.cmd_analyze(args), 0)
            report = out.getvalue()
        self.assertIn("crc16-modbus: cs = f over bytes [0:-2], little-endian  (100%", report)
        self.assertIn("8B:0103        -> 22B:0103        100% of the time", report)
        self.assertIn("22B:0103       @3   0x01 -> 0x00 (1 -> 0), bits 00000001 [flags 00000001], changed at -3.0s",
                      report)
        self.assertIn("rare frame at -2.5s (8B:0106): 01 06 00 10 00 00", report)
        self.assertIn("u16 be @9-10: 250..269", report)
        self.assertIn("   19  counter", report)
        self.assertIn("    8  slow analog", report)
        self.assertIn("   10  slow analog", report)


if __name__ == "__main__":
    unittest.main()
