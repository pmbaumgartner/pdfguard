"""The canary of scripts/modal_bench.py: checks of pdfguard's Linux internals, run in a container like those that read
PDFs, and what the canary shard must give when they read it."""

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import psutil
import stress

import pdfguard
from pdfguard._footprint import footprint

MIB = 2**20
CANARIES = ("report", "wordy", "lengthy", "drawing", "form", "ribbon", "poster", "explosive", "gallery")


def _tests_pdfs() -> Any:
    """tests/pdfs.py, as the container holds it."""
    sys.path.insert(0, "/src/tests")
    import pdfs  # ty: ignore[import-not-found]  # tests/, found on the path above in the container

    return pdfs


def member(name: str) -> str:
    """How the canary shard names the PDF of tests/pdfs.py that `name` builds."""
    return f"tests/pdfs.py::{name}"


def canaries() -> list[tuple[str, bytes]]:
    """The canary shard's PDFs, by name, as tests/pdfs.py builds them now."""
    pdfs = _tests_pdfs()
    return [(name, getattr(pdfs, name)()) for name in CANARIES]


def checks() -> dict[str, dict[str, Any]]:
    """The canary's checks of pdfguard's Linux internals, as Modal's gVisor runtime presents them, by name."""
    pdfs = _tests_pdfs()
    checks: dict[str, dict[str, Any]] = {}
    shm_before = stress.shm_segments()
    work = Path(tempfile.mkdtemp(prefix="canary-"))
    files = {}
    for name in ("drawing", "poster", "explosive", "gallery"):
        files[name] = work / f"{name}.pdf"
        files[name].write_bytes(getattr(pdfs, name)())

    # 1. The test suite.
    tests = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/test_read.py",
            "tests/test_limits.py",
            "tests/test_pypdfium2.py",
        ],
        cwd="/src",
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    checks["pytest"] = {"ok": tests.returncode == 0, "returncode": tests.returncode, "tail": tests.stdout[-3000:]}

    # 2. /proc/<pid>/status counts a process's memory, and a worker over the limit is stopped with MemoryExceeded.
    hold = 300
    probe = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                f"import sys; b = bytearray({hold} * 2**20); b[::4096] = b'1' * len(b[::4096]); "
                "print('ready', flush=True); sys.stdin.read()"
            ),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert probe.stdout is not None
    probe.stdout.readline()
    counted = footprint(probe.pid) / MIB
    rss = psutil.Process(probe.pid).memory_info().rss / MIB
    probe.kill()
    probe.wait()
    checks["footprint_counts_memory"] = {
        "ok": hold <= counted <= hold + 64,
        "held_mib": hold,
        "footprint_mib": round(counted, 1),
        "psutil_rss_mib": round(rss, 1),
    }
    peak = [0]
    with pdfguard.open(files["explosive"], limits=pdfguard.Limits(memory_mib=256)) as document:
        pid = document.worker_pids[0]
        oom_score_adj = Path(f"/proc/{pid}/oom_score_adj").read_text().strip()
        stop = threading.Event()

        def watch() -> None:
            while not stop.is_set():
                peak[0] = max(peak[0], footprint(pid))
                time.sleep(0.005)

        watcher = threading.Thread(target=watch)
        watcher.start()
        began = time.perf_counter()
        try:
            document.render(1, long_edge=512)
            outcome = "rendered"
        except pdfguard.PdfError as error:
            outcome = type(error).__name__
        seconds = time.perf_counter() - began
        stop.set()
        watcher.join()
        after = [document.text(0), document.text(2)]
    checks["memory_exceeded_not_container_oom"] = {
        "ok": outcome == "MemoryExceeded" and after == ["Before", "After"],
        "outcome": outcome,
        "seconds": round(seconds, 2),
        "peak_seen_mib": peak[0] // MIB,
        "pages_after": after,
        "worker_oom_score_adj": oom_score_adj,
    }

    # 3. Bitmaps through /dev/shm: posix_fallocate takes their room.
    shm = os.statvfs("/dev/shm")
    sizes = {}
    try:
        with pdfguard.open(files["drawing"]) as document:
            small = document.render(0)
        with pdfguard.open(files["poster"]) as document:
            large = document.render(0, long_edge=4000, color="rgb")
        sizes = {
            "gray": [small.width, small.height, len(small.data)],
            "rgb": [large.width, large.height, len(large.data)],
        }
        ok = small.complete and large.complete and len(large.data) == 4000 * 4000 * 3
        error = None
    except Exception as raised:
        ok, error = False, f"{type(raised).__name__}: {raised}"
    checks["shm_bitmaps"] = {"ok": ok, "error": error, "sizes": sizes, "shm_mib": shm.f_frsize * shm.f_blocks // MIB}

    # 4. The worker imports cleanly with -P, and nothing is left behind.
    imported = subprocess.run(
        [sys.executable, "-P", "-c", "import pdfguard._worker"], capture_output=True, text=True, check=False
    )
    time.sleep(0.5)
    left = stress.workers()
    leaked = sorted(stress.shm_segments() - shm_before)
    checks["clean_worker"] = {
        "ok": imported.returncode == 0 and left == 0 and not leaked,
        "import": imported.returncode,
        "stderr": imported.stderr[-500:],
        "workers_left": left,
        "shm_leaked": leaked,
        "pdfium_in_caller": sorted({"pypdfium2", "pypdfium2_raw"} & sys.modules.keys()),
    }
    shutil.rmtree(work, ignore_errors=True)
    return checks


def failures(row: dict[str, Any], page: int) -> dict[str, str]:
    return {
        failure["op"]: failure.get("recovery") or failure["error"]
        for failure in row["failures"]
        if failure["page"] == page
    }


def expectations(default: dict[str, Any], tight: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """What the canary shard must give: under the benchmark's limits, and under a 2 s time limit."""
    rows = {row["member"]: row for row in default["rows"]}
    tight_rows = {row["member"]: row for row in tight["rows"]}
    explosive = rows[member("explosive")]
    gallery = tight_rows[member("gallery")]
    all_rows = default["rows"] + tight["rows"]
    out = {
        "no_invariants": {
            "ok": not any(row["invariants"] for row in all_rows)
            and not default["invariants"]
            and not tight["invariants"],
            "found": [row["invariants"] for row in all_rows if row["invariants"]],
        },
        "all_read": {"ok": all(row["doc_status"] == "read" for row in all_rows)},
        "explosive_page_1_lost_others_read": {
            "ok": explosive["failures_total"] == 2
            and failures(explosive, 1).keys() == {"render", "text"}
            and {failure["error"] for failure in explosive["failures"]} <= set(stress.WORKER_LOST),
            "failures": explosive["failures"],
        },
        "gallery_2s_times_out_partial_then_reads_page_1": {
            "ok": failures(gallery, 0) == {"render": "recovered_partial"} and not failures(gallery, 1),
            "failures": gallery["failures"],
        },
    }
    return out


def gallery_at_limits(default: dict[str, Any]) -> list[dict[str, Any]]:
    """Not a check: what the gallery, which takes seconds, does at the benchmark's own limits."""
    return next(row for row in default["rows"] if row["member"] == member("gallery"))["failures"]
