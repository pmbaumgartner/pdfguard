"""What happens to documents that cannot be read, or not within the limits."""

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

import pdfguard
from pdfguard._footprint import footprint

Pdfs = Callable[[str], Path]


def wait_until(condition: Callable[[], bool], seconds: float) -> bool:
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > end:
            return False
        time.sleep(0.01)
    return True


@pytest.mark.parametrize("name, page", [("explosive", 1), ("bomb", 0)])
def test_a_page_over_the_memory_limit_fails_and_the_rest_reads(pdf: Pdfs, name: str, page: int) -> None:
    with pdfguard.open(pdf(name), limits=pdfguard.Limits(memory_mib=256)) as document:
        for read in (document.render, document.text):
            with pytest.raises(pdfguard.MemoryExceeded) as failure:
                read(page)
            assert failure.value.page == page
        assert document.text(len(document) - 1) == "After"


def test_metadata_does_not_load_a_page(pdf: Pdfs) -> None:
    # Loading the second page would pass either limit.
    with pdfguard.open(pdf("explosive"), limits=pdfguard.Limits(timeout_s=2, memory_mib=128)) as document:
        assert document.info.page_count == 3
        assert document.page_size(1) == (612, 792)
        assert document.page_label(1) == ""


def test_a_page_over_the_time_limit_fails_on_time_and_the_rest_reads(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("gallery"), limits=pdfguard.Limits(timeout_s=1)) as document:
        started = time.monotonic()
        with pytest.raises(pdfguard.Timeout) as failure:
            document.render(0)
        assert time.monotonic() - started < 2
        assert failure.value.page == 0
        assert document.text(1) == "After"


def test_a_worker_that_crashes_fails_its_page_and_the_rest_reads(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("gallery"), limits=pdfguard.Limits(timeout_s=60)) as document:
        failures = []

        def render() -> None:
            try:
                document.render(0)
            except pdfguard.PdfError as error:
                failures.append(error)

        worker = document.worker_pid
        assert worker is not None
        thread = threading.Thread(target=render)
        thread.start()
        time.sleep(0.3)  # into the render
        os.kill(worker, signal.SIGSEGV)
        thread.join()
        (failure,) = failures
        assert isinstance(failure, pdfguard.Crashed)
        # Windows has no signals: os.kill ends the process with the signal's number as its exit status.
        assert ("exited with status 11" if sys.platform == "win32" else "SIGSEGV") in str(failure)
        assert document.text(1) == "After"


def test_the_worker_ends_when_its_parent_is_killed_mid_call(pdf: Pdfs) -> None:
    script = (
        "import sys, pdfguard\n"
        "document = pdfguard.open(sys.argv[1], limits=pdfguard.Limits(timeout_s=60))\n"
        "print(document.worker_pid, flush=True)\n"
        "document.render(0)\n"
    )
    parent = subprocess.Popen([sys.executable, "-c", script, pdf("gallery")], stdout=subprocess.PIPE, text=True)
    assert parent.stdout is not None
    worker = int(parent.stdout.readline())
    time.sleep(0.3)  # into the render
    assert footprint(worker) > 0
    parent.kill()
    parent.wait()
    assert wait_until(lambda: footprint(worker) == 0, seconds=3)


def test_closing_a_document_ends_its_worker(pdf: Pdfs) -> None:
    document = pdfguard.open(pdf("report"))
    worker = document.worker_pid
    assert worker is not None
    document.close()
    # Windows keeps a process that has exited on its books for a moment.
    assert wait_until(lambda: footprint(worker) == 0, seconds=1)
    with pytest.raises(ValueError):
        document.text(0)


def test_a_worker_over_the_recycle_threshold_is_replaced_between_calls(pdf: Pdfs) -> None:
    # Any worker holds more than 1 MiB.
    with pdfguard.open(pdf("report"), limits=pdfguard.Limits(recycle_mib=1)) as document:
        first = document.worker_pid
        assert document.text(1) == "Page two of the report"
        assert document.worker_pid != first


def test_a_page_with_more_text_than_the_limit_fails(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("report"), limits=pdfguard.Limits(max_text_chars=10)) as document:
        with pytest.raises(pdfguard.TextTooLong) as failure:
            document.text(0)
        assert failure.value.page == 0


def test_a_document_that_needs_a_password_is_encrypted(encrypted: Path) -> None:
    with pytest.raises(pdfguard.Encrypted) as failure:
        pdfguard.open(encrypted)
    assert failure.value.page is None


def test_a_file_that_is_not_a_pdf_is_damaged(tmp_path: Path) -> None:
    file = tmp_path / "letter.pdf"
    file.write_bytes(b"%PDF-1.7\nDear reader,\n")
    with pytest.raises(pdfguard.Damaged):
        pdfguard.open(file)


def test_a_missing_file_is_the_usual_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        pdfguard.open(tmp_path / "nowhere.pdf")
