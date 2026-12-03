"""Ad-hoc: show bus traffic around the display unplug/replug notes."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # find hpbus from tools/
import json

from hpbus.capture import clock

recs = [json.loads(l) for l in open(sys.argv[1]) if l.strip()]
notes = [r for r in recs if r["type"] == "note" and "isplay" in r["text"]]
t0, t1 = notes[0]["ts"] - 3, notes[-1]["ts"] + 3
prev = None
resumed_at = None
for r in recs:
    if not t0 <= r["ts"] <= t1 + 30 or r["type"] not in ("note", "frame"):
        continue
    if r["type"] == "note":
        print(clock(r["ts"]), "NOTE", r["text"])
        continue
    if prev is not None and r["ts"] - prev > 2:
        print(f"   ... silence {r['ts'] - prev:.1f} s ...")
        resumed_at = r["ts"]
    prev = r["ts"]
    # Before the silence: only the last few frames; after it: the first 20 s in full.
    if resumed_at is None and r["ts"] < notes[0]["ts"] - 1.5:
        continue
    if resumed_at is not None and r["ts"] > resumed_at + 20:
        continue
    print(clock(r["ts"]), r["hex"])
