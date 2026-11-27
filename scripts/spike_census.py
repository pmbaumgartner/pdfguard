"""Spike only: what every page of a corpus costs PDFium to load, to read as text and to draw.

    uv run python -I scripts/spike_census.py OUT.jsonl DIRECTORY_OR_PDF... [--jobs 3] [--max-edge 1024]

Each page is loaded, read and drawn in a worker with generous limits (30 s and
2,560 MiB for each step), and one JSON line records what each step cost. A step
that passes a limit is recorded as stopped; its worker is replaced, and the
steps after it are still measured where they can be.
"""

import argparse
import json
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))

from spike_harness import MIB, Worker, attempt

GIVE_UP_AFTER = 4  # pages in a row with a stopped step
RECYCLE_MIB = 256
LIMITS = {"timeout_s": 30.0, "memory_mib": 2560}


def pdfs(inputs: list[Path]) -> Iterator[Path]:
    for item in inputs:
        if item.is_dir():
            yield from sorted(path for path in item.rglob("*") if path.is_file() and path.suffix.lower() == ".pdf")
        else:
            yield item


def sample(pages: int, most: int) -> list[int]:
    if pages <= most:
        return list(range(pages))
    return sorted({round(i * (pages - 1) / (most - 1)) for i in range(most)})


class Reading:
    """One document, in a worker that is replaced whenever a step stops it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.worker: Worker | None = None

    def open(self) -> dict[str, Any]:
        self.worker = Worker()
        opened = attempt(self.worker, "open", path=str(self.path), **LIMITS)
        if "stopped" in opened or "error" in opened:
            self.close()
        return opened

    def close(self) -> None:
        if self.worker is not None:
            self.worker.kill()
            self.worker = None

    def step(self, op: str, **arguments: Any) -> dict[str, Any]:
        assert self.worker is not None
        result = attempt(self.worker, op, **arguments, **LIMITS)
        if "stopped" in result:
            self.worker = None  # attempt() has ended it
        return result

    def page(self, index: int, max_edge: int) -> dict[str, Any]:
        row: dict[str, Any] = {}
        for op in ("text", "render"):
            if self.worker is None or "load" not in row:
                # The first step, or one after a step that stopped and took the loaded page with it.
                if self.worker is None and "pages" not in self.open():
                    return row
                loaded = self.step("load", index=index)
                row.setdefault("load", loaded)
                if "stopped" in loaded or "error" in loaded:
                    return row
            row[op] = self.step(op, max_edge=max_edge) if op == "render" else self.step(op)
        if self.worker is not None:
            self.step("close")
            # What one page leaves behind is not charged to the next.
            if self.worker is not None and self.worker.footprint() > RECYCLE_MIB * MIB:
                self.close()
        return row


def read(path: Path, max_edge: int, max_pages: int) -> list[dict[str, Any]]:
    reading = Reading(path)
    opened = reading.open()
    name = str(path)
    if "pages" not in opened:
        return [{"file": name, "open": opened}]
    rows: list[dict[str, Any]] = [{"file": name, "open": opened, "bytes": path.stat().st_size}]
    failed = 0
    try:
        for index in sample(opened["pages"], max_pages):
            if failed == GIVE_UP_AFTER:
                rows.append({"file": name, "given_up_at": index})
                break
            if reading.worker is None and "pages" not in reading.open():
                rows.append({"file": name, "given_up_at": index})
                break
            row = reading.page(index, max_edge)
            stopped = any("stopped" in step for step in row.values())
            failed = failed + 1 if stopped else 0
            rows.append({"file": name, "page": index, **row})
    finally:
        reading.close()
    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    parser.add_argument("inputs", nargs="+", type=Path)
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--max-edge", type=int, default=1024)
    parser.add_argument("--max-pages", type=int, default=300, help="Pages read of one document, evenly spaced")
    args = parser.parse_args()
    lock = threading.Lock()
    done = 0
    with args.out.open("w") as out, ThreadPoolExecutor(args.jobs) as pool:

        def one(path: Path) -> None:
            nonlocal done
            try:
                rows = read(path, args.max_edge, args.max_pages)
            except Exception as error:  # the census goes on past a document it could not measure
                rows = [{"file": str(path), "harness_error": f"{type(error).__name__}: {error}"}]
            with lock:
                for row in rows:
                    out.write(json.dumps(row) + "\n")
                out.flush()
                done += 1
                if done % 100 == 0:
                    print(done, "documents", file=sys.stderr, flush=True)

        list(pool.map(one, pdfs(args.inputs)))


if __name__ == "__main__":
    main()
