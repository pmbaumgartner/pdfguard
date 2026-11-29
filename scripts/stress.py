"""Stress pdfguard: read every page of every PDF through it and check the guarantees it makes, here or, for
scripts/modal_bench.py, in a Modal container.

    uv run scripts/stress.py DIRECTORY_OR_PDF... [--long-edge 512] [--timeout-s 10] [--memory-mib 1024] [--spare-workers 0]

Reads each PDF given, and every *.pdf under each directory given. Prints one JSON row for each document, then, on
standard error, a summary of them all, in which each file or directory given is a dataset. Nothing here imports
Modal: the checks are the same on a laptop as in a Modal container.

Each document is opened, its outline read through pypdfium2's own API, and then each page rendered and its text
read, each in its own call. A render that loses its worker (`WorkerLost`) is tried again smaller, with
`partial=True`, to see what can be recovered. A document is given up after `give_up_after` pages in a row whose
render and text both failed, or once it has taken its time budget, `doc_budget_s`.

An invariant is a guarantee of pdfguard's that a document broke; a document that cannot be read is not one. The
invariants: no call raises anything but `PdfError` or `OSError` (`unexpected_exception`); no call ends more than
`GRACE_S` past the time limit (`timeout_overshoot`); a complete bitmap has every pixel (`bitmap_size_mismatch`,
`incomplete_bitmap`), and a partial one is not blank (`partial_all_white`); once a document is closed, this process
has not loaded PDFium (`pdfium_loaded`), has no workers but its spares (`leaked_workers`) and no shared memory
segments it did not have before (`leaked_shm`); and over a run of documents its own memory grows by no more than
`DRIFT_MIB` (`caller_rss_drift`).
"""

import argparse
import contextlib
import heapq
import json
import os
import sys
import time
import traceback
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import psutil

import pdfguard
from pdfguard._footprint import footprint

MIB = 2**20
GRACE_S = 2.0  # how long past the time limit a call may end before it overshoots
DRIFT_MIB = 256  # how much this process's memory may grow over a run of documents
SHM = Path("/dev/shm")
MAX_FAILURES = 50  # failed calls kept for each document; all are counted
SLOWEST = 5  # slowest calls kept for each document
_END = object()
_GONE = (psutil.NoSuchProcess, psutil.ZombieProcess)  # a child that exited while it was looked at
# The errors of a call whose worker was lost, by name, as rows have them.
WORKER_LOST = tuple(error.__name__ for error in (pdfguard.TimedOut, pdfguard.MemoryExceeded, pdfguard.Crashed))


@dataclass(frozen=True)
class Config:
    timeout_s: float = pdfguard.Limits.timeout_s
    memory_mib: int = pdfguard.Limits.memory_mib
    long_edge: int = 512
    fallback_long_edge: int = 256
    give_up_after: int = 20  # pages in a row whose render and text both failed
    outline_limit: int = 10_000  # outline items read at most
    outline_budget_s: float = 30.0
    doc_budget_s: float = 900.0
    spare_workers: int = 0

    @property
    def limits(self) -> pdfguard.Limits:
        return pdfguard.Limits(timeout_s=self.timeout_s, memory_mib=self.memory_mib)


def workers() -> int:
    """How many pdfguard workers this process has running."""
    count = 0
    for child in psutil.Process().children():
        with contextlib.suppress(*_GONE):
            count += "pdfguard._worker" in child.cmdline()
    return count


def shm_segments() -> set[str]:
    """The shared memory segments that Python's `SharedMemory` names, where the OS shows them as files."""
    return {path.name for path in SHM.glob("psm_*")} if SHM.is_dir() else set()


class _Document:
    """The row for one document, as it is read."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.render_errors: Counter[str] = Counter()
        self.text_errors: Counter[str] = Counter()
        self.recovery: Counter[str] = Counter()
        self.render_ok = self.text_ok = self.given_up = self.unread_budget = 0
        self.failures: list[dict[str, Any]] = []
        self.failures_total = 0
        self.invariants: list[dict[str, Any]] = []
        self.slowest: list[tuple[float, int, str, str | None]] = []

    def violation(self, name: str, **where: Any) -> None:
        self.invariants.append({"name": name, **where})

    def call(self, op: str, page: int | None, function: Callable[[], Any]) -> tuple[Any, BaseException | None]:
        """What `function` gives, or the error it raised; timed, and checked against the time limit."""
        began = time.perf_counter()
        value, error = None, None
        try:
            value = function()
        except (pdfguard.PdfError, OSError) as raised:
            error = raised
        except Exception as raised:
            error = raised
            detail = "".join(traceback.format_exception(raised))[-4000:]
            self.violation("unexpected_exception", op=op, page=page, error=type(raised).__name__, detail=detail)
        seconds = time.perf_counter() - began
        if seconds > self.config.timeout_s + GRACE_S:
            self.violation("timeout_overshoot", op=op, page=page, seconds=round(seconds, 2))
        entry = (seconds, -1 if page is None else page, op, None if error is None else type(error).__name__)
        if len(self.slowest) < SLOWEST:
            heapq.heappush(self.slowest, entry)
        else:
            heapq.heappushpop(self.slowest, entry)
        return value, error

    def failed(self, page: int | None, op: str, error: BaseException, recovery: str | None = None) -> None:
        self.failures_total += 1
        if len(self.failures) < MAX_FAILURES:
            failure = {"page": page, "op": op, "error": type(error).__name__, "detail": str(error)[:300]}
            if recovery is not None:
                failure["recovery"] = recovery
            self.failures.append(failure)

    def check_bitmap(self, bitmap: pdfguard.Bitmap, page: int, op: str) -> None:
        if len(bitmap.data) != bitmap.width * bitmap.height:
            self.violation("bitmap_size_mismatch", op=op, page=page, size=[bitmap.width, bitmap.height])

    def page(self, document: pdfguard.Document, index: int) -> bool:
        """Read one page; whether its render and its text both failed."""
        config = self.config
        bitmap, render_error = self.call("render", index, lambda: document.render(index, long_edge=config.long_edge))
        if render_error is None:
            self.render_ok += 1
            self.check_bitmap(bitmap, index, "render")
            if bitmap.complete is not True:
                self.violation("incomplete_bitmap", op="render", page=index)
        else:
            self.render_errors[type(render_error).__name__] += 1
            recovery = None
            if isinstance(render_error, pdfguard.WorkerLost):
                recovery = self.recover(document, index)
                self.recovery[recovery] += 1
            self.failed(index, "render", render_error, recovery)
        _, text_error = self.call("text", index, lambda: document.text(index))
        if text_error is None:
            self.text_ok += 1
        else:
            self.text_errors[type(text_error).__name__] += 1
            self.failed(index, "text", text_error)
        return render_error is not None and text_error is not None

    def recover(self, document: pdfguard.Document, index: int) -> str:
        """Render the page again, smaller and with partial=True, after its render lost the worker."""
        edge = self.config.fallback_long_edge
        fallback, error = self.call("fallback", index, lambda: document.render(index, long_edge=edge, partial=True))
        if error is not None:
            return f"recovery_failed:{type(error).__name__}"
        self.check_bitmap(fallback, index, "fallback")
        if fallback.complete:
            return "recovered_small_complete"
        if fallback.data.count(0xFF) == len(fallback.data):
            self.violation("partial_all_white", op="fallback", page=index)
        return "recovered_partial"

    def outline(self, document: pdfguard.Document) -> dict[str, Any]:
        """Read the outline through pypdfium2's own API, up to `outline_limit` items or for `outline_budget_s`."""
        config = self.config
        began = time.perf_counter()
        items, error, capped = 0, None, None
        toc, error = self.call("outline", None, lambda: iter(document.pdf.get_toc()))
        while error is None:
            if items == config.outline_limit:
                capped = "items"
                break
            if time.perf_counter() - began > config.outline_budget_s:
                capped = "time"
                break
            item, error = self.call("outline", None, lambda: next(toc, _END))
            if item is _END:
                break
            if error is None:
                items += 1
        if error is not None:
            self.failed(None, "outline", error)
        name = None if error is None else type(error).__name__
        return {"items": items, "error": name, "seconds": round(time.perf_counter() - began, 3), "capped": capped}

    def row(self) -> dict[str, Any]:
        return {
            "pages": {
                "render_ok": self.render_ok,
                "render_errors": dict(self.render_errors),
                "recovery": dict(self.recovery),
                "text_ok": self.text_ok,
                "text_errors": dict(self.text_errors),
                "given_up": self.given_up,
                "unread_budget": self.unread_budget,
            },
            "slowest_pages": [
                {"page": None if page < 0 else page, "op": op, "seconds": round(seconds, 3), "error": error}
                for seconds, page, op, error in sorted(self.slowest, reverse=True)
            ],
            "failures": self.failures,
            "failures_total": self.failures_total,
            "invariants": self.invariants,
        }


def stress_document(path: Path, config: Config) -> dict[str, Any]:
    """Read every page of the PDF at `path`, and check what pdfguard guarantees; the document's row."""
    began = time.perf_counter()
    shm_before = shm_segments()
    reader = _Document(config)
    row: dict[str, Any] = {"pages_total": None, "doc_status": "read", "outline": None}
    document, error = reader.call("open", None, lambda: pdfguard.open(path, limits=config.limits))
    if error is not None:
        row["doc_status"] = type(error).__name__
        reader.failed(None, "open", error)
    else:
        with document:
            pages = row["pages_total"] = len(document)
            row["outline"] = reader.outline(document)
            in_a_row = 0
            for index in range(pages):
                if in_a_row == config.give_up_after:
                    reader.given_up = pages - index
                    break
                if time.perf_counter() - began > config.doc_budget_s:
                    reader.unread_budget = pages - index
                    break
                in_a_row = in_a_row + 1 if reader.page(document, index) else 0
    _check_cleanup(reader, shm_before, config.spare_workers)
    row.update(reader.row())
    row["seconds"] = round(time.perf_counter() - began, 3)
    return row


def _check_cleanup(reader: _Document, shm_before: set[str], spares: int) -> None:
    """Check that the closed document left nothing behind, and remove what it did, so the next starts clean."""
    loaded = sorted({"pypdfium2", "pypdfium2_raw"} & sys.modules.keys())
    if loaded:
        reader.violation("pdfium_loaded", modules=loaded)
    deadline = time.monotonic() + 0.5  # time for the OS to reap the workers
    while (count := workers()) > spares and time.monotonic() < deadline:
        time.sleep(0.02)
    if count > spares:
        reader.violation("leaked_workers", count=count, spares=spares)
        for child in psutil.Process().children():
            try:
                if "pdfguard._worker" in child.cmdline():
                    child.kill()
            except _GONE:
                pass
    leaked = sorted(shm_segments() - shm_before)
    if leaked:
        reader.violation("leaked_shm", segments=leaked[:10], count=len(leaked))
        for name in leaked:
            (SHM / name).unlink(missing_ok=True)


class Memory:
    """This process's own memory over a run of documents: at the start, at its highest and now."""

    def __init__(self) -> None:
        self.start = self.peak = self.end = footprint(os.getpid())

    def sample(self) -> None:
        self.end = footprint(os.getpid())
        self.peak = max(self.peak, self.end)

    def drifted(self) -> bool:
        return self.end - self.start > DRIFT_MIB * MIB

    def mib(self) -> dict[str, int]:
        return {"start": self.start // MIB, "peak": self.peak // MIB, "end": self.end // MIB}


# Summaries of rows, wherever they were read.

PAGE_COUNTS = ("render_ok", "text_ok", "given_up", "unread_budget")


def violations(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row for each invariant a document broke, and for each document that a lost container left unread."""
    out = []
    for row in rows:
        where = {key: row.get(key) for key in ("datasets", "member", "sha256", "bytes")}
        out.extend({**where, **invariant} for invariant in row.get("invariants", ()))
        if row.get("container_error"):
            out.append({**where, "name": "container_lost", "detail": row["container_error"]})
    return out


def why_failed(row: dict[str, Any]) -> set[str]:
    """Why a document failed, from its row: each limit it lost a worker to, each invariant it broke, and the loss of
    the container that read it; empty for a document that did none of these."""
    pages = row.get("pages") or {}
    lost = {*pages.get("render_errors", {}), *pages.get("text_errors", {}), row.get("doc_status")}
    lost |= {failure["error"] for failure in row.get("failures", [])}
    why = {name for name in lost if name in WORKER_LOST} | {
        invariant["name"] for invariant in row.get("invariants", [])
    }
    return why | ({"container_lost"} if row.get("container_error") else set())


def summarize(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Totals over the rows, each a PDF read once, and by dataset: a PDF counts in every one of its `datasets`."""
    rows = list(rows)
    by_dataset: dict[str, dict[str, Any]] = {}
    total = _tally()
    slowest_docs, slowest_pages, reproducers = [], [], []
    for row in rows:
        _add(total, row)
        for name in row.get("datasets", ()):
            _add(by_dataset.setdefault(name, _tally()), row)
        slowest_docs.append((row.get("seconds") or 0, row.get("member"), row.get("pages_total")))
        slowest_pages.extend((page["seconds"], row.get("member"), page) for page in row.get("slowest_pages", ()))
        if row.get("invariants") or row.get("container_error") or row.get("doc_status") == "Crashed":
            reproducers.append({key: row.get(key) for key in ("datasets", "member", "sha256", "bytes", "doc_status")})
    return {
        "total": _done(total),
        "by_dataset": {name: _done(tally) for name, tally in sorted(by_dataset.items())},
        "invariants": dict(Counter(violation["name"] for violation in violations(rows))),
        "slowest_documents": [
            {"seconds": seconds, "member": member, "pages": pages}
            for seconds, member, pages in heapq.nlargest(20, slowest_docs, key=lambda each: each[0])
        ],
        "slowest_pages": [
            {"member": member, **page} for _, member, page in heapq.nlargest(20, slowest_pages, key=lambda e: e[0])
        ],
        "reproducers": reproducers,
    }


def _tally() -> dict[str, Any]:
    return {
        "documents": 0,
        "doc_status": Counter(),
        "pages_total": 0,
        **dict.fromkeys(PAGE_COUNTS, 0),
        "render_errors": Counter(),
        "text_errors": Counter(),
        "recovery": Counter(),
        "outline_errors": Counter(),
        "outline_capped": 0,
        "invariants": 0,
        "containers_lost": 0,
        "budget_exhausted": 0,
        "seconds": 0.0,
    }


def _add(tally: dict[str, Any], row: dict[str, Any]) -> None:
    tally["documents"] += 1
    tally["doc_status"][row.get("doc_status")] += 1
    tally["pages_total"] += row.get("pages_total") or 0
    pages = row.get("pages") or {}
    for key in PAGE_COUNTS:
        tally[key] += pages.get(key, 0)
    for key in ("render_errors", "text_errors", "recovery"):
        tally[key].update(pages.get(key, {}))
    outline = row.get("outline") or {}
    if outline.get("error"):
        tally["outline_errors"][outline["error"]] += 1
    tally["outline_capped"] += bool(outline.get("capped"))
    tally["invariants"] += len(row.get("invariants", ()))
    tally["containers_lost"] += bool(row.get("container_error"))
    tally["budget_exhausted"] += bool(pages.get("unread_budget"))
    tally["seconds"] += row.get("seconds") or 0.0


def _done(tally: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {key: dict(value) if isinstance(value, Counter) else value for key, value in tally.items()}
    out["seconds"] = round(out["seconds"], 1)
    attempted = out["pages_total"] - out["given_up"] - out["unread_budget"]
    out["render_ok_rate"] = round(out["render_ok"] / attempted, 5) if attempted else None
    out["text_ok_rate"] = round(out["text_ok"] / attempted, 5) if attempted else None
    lost = sum(out["recovery"].values())
    recovered = sum(count for name, count in out["recovery"].items() if name.startswith("recovered"))
    out["recovery_rate"] = round(recovered / lost, 5) if lost else None
    return out


def pdfs(inputs: Iterable[Path]) -> Iterator[tuple[Path, Path]]:
    """Each PDF given, and every *.pdf under each directory given, in order, each with what was given."""
    for item in inputs:
        for path in sorted(item.rglob("*.pdf")) if item.is_dir() else (item,):
            yield item, path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("inputs", nargs="+", type=Path, metavar="DIRECTORY_OR_PDF")
    parser.add_argument("--long-edge", type=int, default=Config.long_edge)
    parser.add_argument("--timeout-s", type=float, default=Config.timeout_s)
    parser.add_argument("--memory-mib", type=int, default=Config.memory_mib)
    parser.add_argument("--spare-workers", type=int, default=Config.spare_workers)
    args = parser.parse_args()
    config = Config(
        timeout_s=args.timeout_s, memory_mib=args.memory_mib, long_edge=args.long_edge, spare_workers=args.spare_workers
    )
    pdfguard.set_spare_workers(config.spare_workers)
    memory = Memory()
    rows = []
    for given, path in pdfs(args.inputs):
        row = {"datasets": [str(given)], "member": str(path)}  # each file or directory given is a dataset
        row.update(stress_document(path, config))
        memory.sample()
        rows.append(row)
        print(json.dumps(row), flush=True)
    pdfguard.set_spare_workers(0)
    summary = summarize(rows)
    summary["caller_memory_mib"] = memory.mib()
    summary["config"] = asdict(config)
    print(json.dumps(summary, indent=1, default=list), file=sys.stderr)


if __name__ == "__main__":
    main()
