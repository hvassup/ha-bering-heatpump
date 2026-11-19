"""Size-rotated JSON Lines log. Rotated files are gzipped, and the oldest are
deleted once the total passes a budget, so the SD card cannot fill up."""
from __future__ import annotations

import gzip
import json
import shutil
import threading
import time
from pathlib import Path


class RotatingJsonl:
    def __init__(self, directory: Path, prefix: str = "capture", max_bytes: int = 20_000_000,
                 keep_bytes: int = 2_000_000_000, header: dict | None = None):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.prefix, self.max_bytes, self.keep_bytes = prefix, max_bytes, keep_bytes
        self._header = header or {}
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        # A plain .jsonl left behind means the previous run was killed mid-file.
        for leftover in sorted(self.dir.glob(f"{prefix}-*.jsonl")):
            self._compress(leftover)
        self._open()

    @property
    def path(self) -> Path:
        return self._path

    def _open(self) -> None:
        stamp = time.strftime("%Y%m%dT%H%M%S")
        path = self.dir / f"{self.prefix}-{stamp}.jsonl"
        n = 1
        while path.exists() or path.with_suffix(".jsonl.gz").exists():
            path = self.dir / f"{self.prefix}-{stamp}-{n}.jsonl"
            n += 1
        self._path = path
        self._f = open(path, "a", encoding="utf-8", buffering=1)
        self._size = 0
        # Every file starts with the capture settings so it can be analysed on its own.
        self.write({"type": "meta", "ts": round(time.time(), 6), **self._header})

    def write(self, record: dict) -> None:
        line = json.dumps(record, separators=(",", ":")) + "\n"
        self._f.write(line)
        self._size += len(line)
        if self._size >= self.max_bytes:
            self.rotate()

    def rotate(self) -> None:
        old = self._path
        self._f.close()
        self._open()
        thread = threading.Thread(target=self._compress, args=(old,), daemon=True)
        thread.start()
        self._threads = [t for t in self._threads if t.is_alive()] + [thread]

    def _compress(self, path: Path) -> None:
        gz = path.with_suffix(".jsonl.gz")
        tmp = gz.with_name(gz.name + ".tmp")
        with open(path, "rb") as src, gzip.open(tmp, "wb") as dst:
            shutil.copyfileobj(src, dst)
        tmp.replace(gz)
        path.unlink()
        self._prune()

    def _prune(self) -> None:
        with self._lock:
            archives = sorted(self.dir.glob(f"{self.prefix}-*.jsonl.gz"))
            total = sum(p.stat().st_size for p in archives) + getattr(self, "_size", 0)
            while archives and total > self.keep_bytes:
                oldest = archives.pop(0)
                total -= oldest.stat().st_size
                oldest.unlink()

    def close(self) -> None:
        self._f.close()
        for thread in self._threads:
            thread.join()
