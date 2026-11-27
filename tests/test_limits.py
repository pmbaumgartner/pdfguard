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
from pdfguard import _guard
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
        for read in (document.guard.render, document.guard.text):
            with pytest.raises(pdfguard.MemoryExceeded) as failure:
                read(page)
            assert failure.value.page == page
        assert document.guard.text(len(document) - 1) == "After"


def test_a_render_stopped_by_a_limit_keeps_what_was_drawn(pdf: Pdfs) -> None:
    # The band is drawn at once, and the images below it take seconds.
    with (
        pdfguard.open(pdf("gallery"), limits=pdfguard.Limits(timeout_s=2)) as document,
        pytest.raises(pdfguard.Timeout) as failure,
    ):
        document.guard.render(0)
    partial = failure.value.partial
    assert partial is not None
    assert (partial.width, partial.height, partial.color) == (612, 792, "gray")
    assert partial.data[10 * 612 + 300] == 0  # the band
    assert partial.data[100 * 612 + 600] == 255  # the margin beside the images, where nothing is drawn


def test_a_render_stopped_before_it_draws_keeps_nothing_not_even_the_page_before(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("explosive"), limits=pdfguard.Limits(memory_mib=256)) as document:
        assert min(document.guard.render(0).data) == 0  # its text, in the memory the next bitmap is drawn in
        with pytest.raises(pdfguard.MemoryExceeded) as failure:
            document.guard.render(1)  # stopped while the page loads
    assert failure.value.partial is None


def test_opening_a_document_loads_no_page(pdf: Pdfs) -> None:
    # Loading the second page would pass either limit.
    with pdfguard.open(pdf("explosive"), limits=pdfguard.Limits(timeout_s=2, memory_mib=128)) as document:
        assert len(document) == 3


def test_a_page_over_the_time_limit_fails_on_time_and_the_rest_reads(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("gallery"), limits=pdfguard.Limits(timeout_s=1)) as document:
        started = time.monotonic()
        with pytest.raises(pdfguard.Timeout) as failure:
            document.guard.render(0)
        assert time.monotonic() - started < 2
        assert failure.value.page == 0
        assert document.guard.text(1) == "After"


def test_a_worker_that_crashes_fails_its_page_and_the_rest_reads(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("gallery"), limits=pdfguard.Limits(timeout_s=60)) as document:
        failures = []

        def render() -> None:
            try:
                document.guard.render(0)
            except pdfguard.PdfError as error:
                failures.append(error)

        worker = document.worker_pid
        assert worker is not None
        thread = threading.Thread(target=render)
        thread.start()
        time.sleep(1)  # into the render: past the band, among the images
        # Killed, not segfaulted: a SIGSEGV would have macOS file a crash report for each run.
        # Windows has no SIGKILL, and ends the process for any signal it is given.
        stop = signal.SIGTERM if sys.platform == "win32" else signal.SIGKILL
        os.kill(worker, stop)
        thread.join()
        (failure,) = failures
        assert isinstance(failure, pdfguard.Crashed)
        # Windows has no signals: os.kill ends the process with the signal's number as its exit status.
        assert (f"exited with status {int(stop)}" if sys.platform == "win32" else "SIGKILL") in str(failure)
        assert failure.partial is not None
        assert failure.partial.data[10 * 612 + 300] == 0  # the band, drawn before the worker died
        assert document.guard.text(1) == "After"


def test_the_worker_ends_when_its_parent_is_killed_mid_call(pdf: Pdfs) -> None:
    script = (
        "import sys, pdfguard\n"
        "document = pdfguard.open(sys.argv[1], limits=pdfguard.Limits(timeout_s=60))\n"
        "print(document.worker_pid, flush=True)\n"
        "document.guard.render(0)\n"
    )
    parent = subprocess.Popen([sys.executable, "-c", script, pdf("gallery")], stdout=subprocess.PIPE, text=True)
    assert parent.stdout is not None
    worker = int(parent.stdout.readline())
    time.sleep(0.3)  # into the render
    assert footprint(worker) > 0
    parent.kill()
    parent.wait()
    assert wait_until(lambda: footprint(worker) == 0, seconds=3)


def test_a_reply_before_the_first_sample_is_held_to_the_memory_limit(
    pdf: Pdfs, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_guard, "POLL_S", 60)  # every reply comes before the first sample
    # Any worker holds more than 1 MiB.
    with pytest.raises(pdfguard.MemoryExceeded):
        pdfguard.open(pdf("report"), limits=pdfguard.Limits(memory_mib=1))


def test_a_bitmap_that_finds_no_shared_memory_fails_and_the_document_reads_on(
    pdf: Pdfs, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = pdfguard.open(pdf("drawing"))
    document.guard.render(0)

    def full(*arguments: object, **keywords: object) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(_guard, "SharedMemory", full)
        with pytest.raises(OSError):
            document.guard.render(0, dpi=144)  # a larger segment than the first
    assert document.guard.render(0).width == 100
    document.close()


def test_closing_a_document_ends_its_worker(pdf: Pdfs) -> None:
    document = pdfguard.open(pdf("report"))
    worker = document.worker_pid
    assert worker is not None
    document.close()
    # Windows keeps a process that has exited on its books for a moment.
    assert wait_until(lambda: footprint(worker) == 0, seconds=1)
    with pytest.raises(ValueError):
        document.guard.text(0)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="the platform has no os.fork")
def test_a_forked_process_can_neither_read_its_parents_document_nor_close_it(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("drawing")) as document:
        document.guard.render(0)  # the bitmaps' shared memory, which the child must not remove
        child = os.fork()
        if child == 0:
            try:
                document.guard.text(0)
            except RuntimeError:
                document.close()
                os._exit(0)
            finally:
                os._exit(1)  # read, or failed some other way
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        assert document.guard.render(0, dpi=144).width == 200  # a new segment, in place of the first


def test_a_worker_over_the_recycle_threshold_is_replaced_between_calls(pdf: Pdfs) -> None:
    # Any worker holds more than 1 MiB.
    with pdfguard.open(pdf("report"), limits=pdfguard.Limits(recycle_mib=1)) as document:
        first = document.worker_pid
        assert document.guard.text(1) == "Page two of the report"
        assert document.worker_pid != first


def test_a_page_with_more_text_than_the_limit_fails(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("report"), limits=pdfguard.Limits(max_text_chars=10)) as document:
        with pytest.raises(pdfguard.TextTooLong) as failure:
            document.guard.text(0)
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
