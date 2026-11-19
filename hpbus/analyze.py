"""Offline analysis of capture files: frame types, polling pattern, checksum,
byte roles, and which bytes change around each annotation."""
from __future__ import annotations

import bisect
import gzip
import json
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from functools import reduce
from pathlib import Path

from . import checksums
from .capture import DEFAULT_DIR, clock


@dataclass
class F:
    ts: float
    data: bytes
    gap_ms: float | None
    kind: str = ""


def heading(title: str) -> None:
    print(f"\n== {title} " + "=" * max(0, 70 - len(title)))


def parse_time(text: str | None) -> float | None:
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return datetime.fromisoformat(text).timestamp()


def capture_files(paths: list[str]) -> list[Path]:
    files = []
    for p in map(Path, paths or [DEFAULT_DIR]):
        if p.is_dir():
            files += list(p.glob("capture-*.jsonl.gz")) + list(p.glob("capture-*.jsonl"))
        else:
            files.append(p)
    return sorted(files, key=lambda p: p.name)  # names start with the creation time


def load(paths, since=None, until=None):
    frames, notes, metas, problems = [], [], [], []
    files = capture_files(paths)
    for path in files:
        opener = gzip.open if path.suffix == ".gz" else open
        try:
            with opener(path, "rt", encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        problems.append(f"{path.name}: unreadable line")  # e.g. cut off by a power loss
                        continue
                    ts = rec.get("ts", 0)
                    if (since and ts < since) or (until and ts > until):
                        continue
                    kind = rec.get("type")
                    if kind == "frame":
                        frames.append(F(ts, bytes.fromhex(rec["hex"]), rec.get("gap_ms")))
                    elif kind == "note":
                        notes.append(rec)
                    elif kind == "meta":
                        metas.append(rec)
        except (EOFError, OSError) as e:
            problems.append(f"{path.name}: {e}")
    frames.sort(key=lambda f: f.ts)
    notes.sort(key=lambda n: n["ts"])
    return files, frames, notes, metas, problems


def mode(values):
    return Counter(values).most_common(1)[0][0]


def median_period(frames: list[F]) -> float | None:
    diffs = [b.ts - a.ts for a, b in zip(frames, frames[1:])]
    return statistics.median(diffs) if diffs else None


# ------------------------------------------------------------ sections

def overview(files, frames, notes, metas, problems) -> None:
    heading("Overview")
    print(f"files: {len(files)}   frames: {len(frames)}   annotations: {len(notes)}")
    if frames:
        span = frames[-1].ts - frames[0].ts
        start = datetime.fromtimestamp(frames[0].ts).strftime("%Y-%m-%d %H:%M:%S")
        print(f"from {start}, span {span / 3600:.2f} h")
    for setting in sorted({(m.get("baud"), m.get("format"), m.get("gap_ms"), m.get("low_latency")) for m in metas},
                          key=str):
        print("capture settings: baud {} {} gap {} ms low_latency {}".format(*setting))
    for p in problems[:5]:
        print(f"warning: {p}")
    if len(problems) > 5:
        print(f"warning: {len(problems) - 5} more problems")


def group(frames: list[F], key_bytes: int) -> dict[str, list[F]]:
    groups = defaultdict(list)
    for f in frames:
        f.kind = f"{len(f.data)}B:{f.data[:key_bytes].hex()}"
        groups[f.kind].append(f)
    return dict(sorted(groups.items(), key=lambda kv: -len(kv[1])))


def frame_types(groups, total: int, max_types: int) -> None:
    heading("Frame types (length : first bytes)")
    print(f"{'type':<14} {'count':>7} {'share':>6} {'period':>9} {'distinct':>8}  example")
    for kind, fs in list(groups.items())[:max_types]:
        period = median_period(fs)
        p = f"{period:.3f}s" if period is not None else "-"
        example = fs[-1].data.hex(" ")
        print(f"{kind:<14} {len(fs):>7} {len(fs) / total:>6.1%} {p:>9} {len({f.data for f in fs}):>8}  "
              f"{example[:72]}{'...' if len(example) > 72 else ''}")
    rest = list(groups.values())[max_types:]
    if rest:
        print(f"... {len(rest)} more types with {sum(map(len, rest))} frames in total")


def sequence(frames: list[F], groups, max_types: int) -> None:
    heading("Sequence (what follows each type)")
    succ: dict[str, Counter] = defaultdict(Counter)
    gaps = defaultdict(list)
    for a, b in zip(frames, frames[1:]):
        succ[a.kind][b.kind] += 1
        gaps[a.kind, b.kind].append(b.gap_ms if b.gap_ms is not None else (b.ts - a.ts) * 1000)
    dominant = {}
    for kind in list(groups)[:max_types]:
        if not succ[kind]:
            continue
        nxt, count = succ[kind].most_common(1)[0]
        share = count / sum(succ[kind].values())
        gap = statistics.median(gaps[kind, nxt])
        dominant[kind] = (nxt, share, gap)
        hint = "  <- request/response?" if share >= 0.8 and gap < 100 else ""
        print(f"{kind:<14} -> {nxt:<14} {share:>5.0%} of the time, median silence {gap:7.1f} ms{hint}")

    # Follow the dominant successor from the most common type to show the polling cycle.
    start = next(iter(groups))
    chain, kind = [start], start
    while kind in dominant and len(chain) < 40:
        kind = dominant[kind][0]
        if kind in chain:
            break
        chain.append(kind)
    period = median_period(groups[start])
    print(f"\ncycle from the most common type: {' -> '.join(chain)}")
    if period:
        print(f"{start} repeats every {period:.3f} s (median)")


def checksum_section(groups, frames: list[F], max_types: int) -> dict[str, checksums.Hit]:
    heading("Checksum")
    hits = checksums.search([f.data for f in frames])
    if hits:
        print("best over all frames:")
        for h in hits[:5]:
            print(f"  {h.describe()}")
    print("\nbest per frame type:")
    per_type = {}
    for kind, fs in list(groups.items())[:max_types]:
        hit = checksums.best([f.data for f in fs])
        if hit is None:
            print(f"  {kind:<14} too few distinct frames to tell")
            continue
        if hit.ratio < 0.95 and hits and hits[0].ratio >= 0.95:
            hit = hits[0]  # one scheme for the whole bus is more likely than none
        per_type[kind] = hit
        verdict = hit.describe() if hit.ratio >= 0.9 else f"no convincing match (best {hit.describe()})"
        print(f"  {kind:<14} {verdict}")
    return {k: h for k, h in per_type.items() if h.ratio >= 0.95}


def classify(values: list[int]) -> str:
    distinct = sorted(set(values))
    if len(distinct) == 1:
        return "const"
    deltas = [(b - a) & 0xFF for a, b in zip(values, values[1:]) if a != b]
    rate = len(deltas) / (len(values) - 1)
    if len(distinct) > 4 and rate > 0.5 and sum(d == 1 for d in deltas) / len(deltas) >= 0.9:
        return "counter"
    signed = [d - 256 if d > 127 else d for d in deltas]
    small_steps = statistics.median(abs(d) for d in signed) <= 2 and rate < 0.2
    # Three or more neighbouring values look like a level (e.g. a temperature), not bit flags.
    if len(distinct) <= 4 and not (len(distinct) >= 3 and distinct[-1] - distinct[0] == len(distinct) - 1):
        bits = reduce(lambda acc, v: acc | (v ^ distinct[0]), distinct, 0)
        return f"flags {bits:08b}"
    if small_steps:
        return "slow analog"
    return "varying"


def byte_roles(groups, cs_hits, max_types: int) -> dict[tuple[str, int], str]:
    heading("Byte roles per frame type")
    roles = {}
    for kind, fs in list(groups.items())[:max_types]:
        length = len(fs[0].data)
        cs_offsets = set(cs_hits[kind].offsets(length)) if kind in cs_hits else set()
        print(f"\n{kind}  ({len(fs)} frames)")
        print(f"  {'off':>3}  {'role':<16} {'distinct':>8} {'min':>4} {'max':>4} {'mode':>4} {'changes':>7}")
        for off in range(length):
            values = [f.data[off] for f in fs]
            role = "checksum" if off in cs_offsets else classify(values)
            roles[kind, off] = role
            if role == "const":
                print(f"  {off:>3}  {role:<16} {'':>8} {'':>4} {'':>4} {values[0]:>4x}")
                continue
            changes = sum(a != b for a, b in zip(values, values[1:])) / max(len(values) - 1, 1)
            print(f"  {off:>3}  {role:<16} {len(set(values)):>8} {min(values):>4} {max(values):>4} "
                  f"{mode(values):>4x} {changes:>7.1%}")
        for off in range(length - 1):
            if {off, off + 1} & cs_offsets:
                continue
            for order, hi, lo in (("be", off, off + 1), ("le", off + 1, off)):
                his = [f.data[hi] for f in fs]
                if not 1 < len(set(his)) <= 4:
                    continue
                words = [(f.data[hi] << 8) | f.data[lo] for f in fs]
                deltas = [abs(b - a) for a, b in zip(words, words[1:]) if a != b]
                if deltas and statistics.median(deltas) <= 16:
                    print(f"  u16 {order} @{off}-{off + 1}: {min(words)}..{max(words)} "
                          f"(signed {to_signed(min(words))}..{to_signed(max(words))}) changes smoothly")
    return roles


def to_signed(word: int) -> int:
    return word - 0x10000 if word & 0x8000 else word


def annotations(frames: list[F], notes, groups, roles, args) -> None:
    heading("Changes around annotations")
    if not notes:
        print("no annotations in this capture")
        return
    times = [f.ts for f in frames]
    rare_limit = max(20, len(frames) // 100)

    def window(t0, t1):
        return frames[bisect.bisect_left(times, t0):bisect.bisect_left(times, t1)]

    for note in notes:
        t = note["ts"]
        print(f"\n[{clock(t)}] {note['text']}")
        before = window(t - args.lead - args.before, t - args.lead)
        around = window(t - args.lead, t + args.settle)
        after = window(t + args.settle, t + args.after)
        if not before or not after:
            print("  not enough frames before/after this annotation")
            continue
        for f in around:
            if len(groups[f.kind]) < rare_limit:
                print(f"  rare frame at {f.ts - t:+.1f}s ({f.kind}): {f.data.hex(' ')}")
        found = False
        for kind in groups:
            fb = [f for f in before if f.kind == kind]
            fa = [f for f in after if f.kind == kind]
            if not fb or not fa:
                continue
            series = [f for f in before + around + after if f.kind == kind]
            for off in range(len(fb[0].data)):
                role = roles.get((kind, off), "")
                if not args.all and role in ("checksum", "counter"):
                    continue
                vb, va = mode(f.data[off] for f in fb), mode(f.data[off] for f in fa)
                if vb == va:
                    continue
                found = True
                last_old = max((i for i, f in enumerate(series) if f.data[off] == vb), default=None)
                when = ""
                if last_old is not None and last_old + 1 < len(series):
                    when = f", changed at {series[last_old + 1].ts - t:+.1f}s"
                print(f"  {kind:<14} @{off:<3} 0x{vb:02x} -> 0x{va:02x} ({vb} -> {va}), "
                      f"bits {vb ^ va:08b}{f' [{role}]' if role else ''}{when}")
        if not found:
            print("  no byte settled on a new value")


def cmd_analyze(args) -> int:
    files, frames, notes, metas, problems = load(args.paths, parse_time(args.since), parse_time(args.until))
    overview(files, frames, notes, metas, problems)
    if not frames:
        print("\nNo frames to analyse.")
        return 1
    groups = group(frames, args.key_bytes)
    frame_types(groups, len(frames), args.max_types)
    sequence(frames, groups, args.max_types)
    cs_hits = checksum_section(groups, frames, args.max_types)
    roles = byte_roles(groups, cs_hits, args.max_types)
    annotations(frames, notes, groups, roles, args)
    return 0


def add_command(sub) -> None:
    p = sub.add_parser("analyze", help="analyse capture files")
    p.add_argument("paths", nargs="*", help=f"capture files or directories (default {DEFAULT_DIR})")
    p.add_argument("--since", help="start time, e.g. '2026-10-29 18:00' or a unix timestamp")
    p.add_argument("--until", help="end time")
    p.add_argument("--key-bytes", type=int, default=2, help="leading bytes that define a frame type (default 2)")
    p.add_argument("--max-types", type=int, default=12, help="frame types to show in detail (default 12)")
    p.add_argument("--lead", type=float, default=10,
                   help="seconds an annotation may lag the action it describes (default 10)")
    p.add_argument("--before", type=float, default=30, help="baseline window length before that (default 30)")
    p.add_argument("--settle", type=float, default=2, help="seconds after the annotation to skip (default 2)")
    p.add_argument("--after", type=float, default=30, help="end of the comparison window (default 30)")
    p.add_argument("--all", action="store_true", help="also report checksum and counter bytes")
    p.set_defaults(func=cmd_analyze)
