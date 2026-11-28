"""Read every page of every PDF under the given files and directories through
pdfguard, and report what happened.

    uv run scripts/soak.py DIRECTORY_OR_PDF... [--jobs 1] [--long-edge 512] [--timeout-s 10] [--memory-mib 1024]

For each document: its outline, through pypdfium2's own API, then each page's
bitmap and text, through pdfguard's. A document is given up after 20 pages in
a row have failed. Prints one JSON object: documents and pages by outcome,
pages a second, this process's own memory at the start, at its highest and at
the end, the workers it left running (there should be none), and the slowest
and the failed pages.
"""

import argparse
import heapq
import itertools
import json
import os
import time
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil

import pdfguard
from pdfguard._footprint import footprint

GIVE_UP_AFTER = 20  # failed pages in a row
OUTLINE_LIMIT = 10_000  # outline items read at most
MIB = 2**20


@dataclass
class Outcome:
    document: str = "read"  # or the name of the error that kept it from opening
    pages: Counter[str] = field(default_factory=Counter)
    failures: list[dict[str, Any]] = field(default_factory=list)
    timings: list[tuple[float, str, int]] = field(default_factory=list)  # seconds, file, page

    def failed(self, path: Path, error: Exception, **where: Any) -> None:
        self.failures.append({"file": str(path), **where, "error": type(error).__name__, "detail": str(error)})


def workers() -> int:
    """How many pdfguard workers this process has running."""
    return sum("pdfguard._worker" in child.cmdline() for child in psutil.Process().children())


def pdfs(inputs: list[Path]) -> Iterator[Path]:
    for item in inputs:
        if item.is_dir():
            yield from sorted(item.rglob("*.pdf"))
        else:
            yield item


def read(path: Path, limits: pdfguard.Limits, long_edge: int) -> Outcome:
    outcome = Outcome()
    try:
        document = pdfguard.open(path, limits=limits)
    except (pdfguard.PdfError, OSError) as error:  # OSError: a file gone or unreadable
        outcome.document = type(error).__name__
        outcome.failed(path, error)
        return outcome
    with document:
        try:
            for _ in itertools.islice(document.pdf.get_toc(), OUTLINE_LIMIT):
                pass
        except pdfguard.PdfError as error:
            outcome.failed(path, error, outline=True)
        failed_in_a_row = 0
        for index in range(len(document)):
            if failed_in_a_row == GIVE_UP_AFTER:
                outcome.pages["given up"] += len(document) - index
                break
            began = time.perf_counter()
            try:
                document.render(index, long_edge=long_edge)
                document.text(index)
            except (pdfguard.PdfError, OSError) as error:  # OSError: the file gone, or no room in /dev/shm
                failed_in_a_row += 1
                outcome.pages[type(error).__name__] += 1
                outcome.failed(path, error, page=index)
            else:
                failed_in_a_row = 0
                outcome.pages["read"] += 1
            outcome.timings.append((time.perf_counter() - began, str(path), index))
    return outcome


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("inputs", nargs="+", type=Path, metavar="DIRECTORY_OR_PDF")
    parser.add_argument("--jobs", type=int, default=1, help="Documents read at a time [1]")
    parser.add_argument("--long-edge", type=int, default=512, help="Longer edge of each bitmap in pixels [512]")
    parser.add_argument("--timeout-s", type=float, default=pdfguard.Limits.timeout_s)
    parser.add_argument("--memory-mib", type=int, default=pdfguard.Limits.memory_mib)
    args = parser.parse_args()
    limits = pdfguard.Limits(timeout_s=args.timeout_s, memory_mib=args.memory_mib)

    me = os.getpid()
    start = highest = footprint(me)
    documents: Counter[str] = Counter()
    pages: Counter[str] = Counter()
    failures = []
    slowest: list[tuple[float, str, int]] = []
    began = time.perf_counter()
    with ThreadPoolExecutor(args.jobs) as pool:
        for outcome in pool.map(lambda path: read(path, limits, args.long_edge), pdfs(args.inputs)):
            documents[outcome.document] += 1
            pages += outcome.pages
            failures += outcome.failures
            slowest = heapq.nlargest(10, slowest + outcome.timings)
            highest = max(highest, footprint(me))
    seconds = time.perf_counter() - began
    print(
        json.dumps(
            {
                "documents": dict(documents),
                "pages": dict(pages),
                "seconds": round(seconds, 1),
                "pages_per_second": round(sum(pages.values()) / seconds, 1),
                "own_memory_mib": {"start": start // MIB, "highest": highest // MIB, "end": footprint(me) // MIB},
                "workers_left": workers(),
                "slowest": [{"seconds": round(took, 2), "file": file, "page": index} for took, file, index in slowest],
                "failures": failures,
            },
            indent=1,
        )
    )


if __name__ == "__main__":
    main()
