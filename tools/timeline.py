"""Ad-hoc: decode the Modbus cycle into registers and print a change timeline with notes."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # find hpbus from tools/
from hpbus.analyze import load
from hpbus.capture import clock

files, frames, notes, metas, problems = load(sys.argv[1:])
ANALOG = {f"IR{i}" for i in (0, 1, 2, 4, 5, 6, 7, 8, 9, 14)}  # noisy; shown only as snapshots at notes

state, events = {}, []
for f in frames:
    d = f.data
    if len(d) < 5 or d[0] != 2:
        continue
    fc = d[1]
    fields = {}
    if fc == 0x0F and len(d) == 11:
        fields["coils"] = f"{d[7]:08b}"
    elif fc == 0x10 and len(d) == 29:
        fields.update({f"HR{i}": int.from_bytes(d[7 + 2 * i:9 + 2 * i], "big") for i in range(10)})
    elif fc == 0x02 and len(d) == 11:
        fields["DI"] = " ".join(f"{b:08b}" for b in d[3:9])
    elif fc == 0x04 and len(d) == 39:
        fields.update({f"IR{i}": int.from_bytes(d[3 + 2 * i:5 + 2 * i], "big") for i in range(17)})
    for k, v in fields.items():
        if state.get(k) != v and k not in ANALOG:
            if k in state:
                events.append((f.ts, f"{k}: {state[k]} -> {v}"))
        state[k] = v
    if fc == 0x04 and len(d) == 39:
        events.append((f.ts, None, dict(fields)))

ni = 0
last_snapshot = None
for ev in events:
    ts = ev[0]
    while ni < len(notes) and notes[ni]["ts"] <= ts:
        snap = " ".join(f"{k}={last_snapshot[k]}" for k in sorted(ANALOG, key=lambda s: int(s[2:]))) if last_snapshot else ""
        print(f"{clock(notes[ni]['ts'])}  NOTE  {notes[ni]['text']}\n              {snap}")
        ni += 1
    if ev[1] is None:
        last_snapshot = ev[2]
    else:
        print(f"{clock(ts)}        {ev[1]}")
for n in notes[ni:]:
    print(f"{clock(n['ts'])}  NOTE  {n['text']}")
