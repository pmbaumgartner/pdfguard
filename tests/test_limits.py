"""What happens to documents that cannot be read, or not within the limits."""

import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

import psutil
import pytest

import pdfguard
from pdfguard import _process, _session
from pdfguard._footprint import footprint

Pdfs = Callable[[str], Path]
# Killed, not segfaulted: a SIGSEGV would have macOS file a crash report for each run.
# Windows has no SIGKILL, and ends the process for any signal it is given.
STOP = signal.SIGTERM if sys.platform == "win32" else signal.SIGKILL


def workers() -> set[int]:
    """The process IDs of the pdfguard workers this process has running."""
    return {child.pid for child in psutil.Process().children() if "pdfguard._worker" in child.cmdline()}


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
    with pdfguard.open(pdf("gallery"), limits=pdfguard.Limits(timeout_s=2)) as document:
        partial = document.guard.render(0, partial=True)
    assert not partial.complete
    assert (partial.width, partial.height, partial.color) == (612, 792, "gray")
    assert partial.data[10 * 612 + 300] == 0  # the band
    assert partial.data[100 * 612 + 600] == 255  # the margin beside the images, where nothing is drawn


def test_a_render_stopped_before_it_draws_keeps_nothing_not_even_the_page_before(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("explosive"), limits=pdfguard.Limits(memory_mib=256)) as document:
        assert min(document.guard.render(0).data) == 0  # its text, in the memory the next bitmap is drawn in
        with pytest.raises(pdfguard.MemoryExceeded):
            document.guard.render(1, partial=True)  # stopped while the page loads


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
        os.kill(worker, STOP)
        thread.join()
        (failure,) = failures
        assert isinstance(failure, pdfguard.Crashed)
        # Windows has no signals: os.kill ends the process with the signal's number as its exit status.
        assert (f"exited with status {int(STOP)}" if sys.platform == "win32" else "SIGKILL") in str(failure)
        assert document.guard.text(1) == "After"


def test_a_document_with_two_workers_reads_a_page_while_another_is_drawn(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("gallery"), limits=pdfguard.Limits(timeout_s=60), workers=2) as document:

        def render() -> None:
            with suppress(pdfguard.PdfError):  # its worker is killed below
                document.guard.render(0)

        thread = threading.Thread(target=render)
        thread.start()
        time.sleep(0.3)  # into the render, which takes seconds
        assert document.guard.text(1) == "After"
        assert thread.is_alive()  # read beside the render, not after it
        first = document.worker_pid
        assert first is not None
        (second,) = workers() - {first}
        os.kill(first, STOP)
        thread.join()
    assert wait_until(lambda: footprint(second) == 0, seconds=1)  # closing the document ends every worker


def test_closing_a_document_ends_the_wait_of_every_thread_waiting_for_a_worker(pdf: Pdfs) -> None:
    document = pdfguard.open(pdf("gallery"), limits=pdfguard.Limits(timeout_s=1), workers=2)
    closed: list[ValueError] = []

    def render() -> None:
        with suppress(pdfguard.PdfError):  # past the time limit
            document.guard.render(0)

    def text() -> None:
        try:
            document.guard.text(1)
        except ValueError as error:
            closed.append(error)

    # Daemons: a thread that never returns fails the test without holding up the end of the run.
    renders = [threading.Thread(target=render, daemon=True) for _ in range(2)]
    texts = [threading.Thread(target=text, daemon=True) for _ in range(4)]
    for thread in renders:
        thread.start()
    time.sleep(0.3)  # both workers drawing, which takes seconds
    for thread in texts:
        thread.start()
    time.sleep(0.2)  # every text waiting for a worker
    document.close()
    for thread in renders + texts:
        thread.join(timeout=5)
    assert not any(thread.is_alive() for thread in renders + texts)
    assert len(closed) == len(texts)


def test_a_document_takes_a_worker_started_ahead(pdf: Pdfs) -> None:
    pdfguard.warm(1)
    try:
        (ahead,) = workers()
        with pdfguard.open(pdf("report")) as document:
            assert document.worker_pid == ahead
            assert document.guard.text(0) == "Page one of the report"
        (after,) = workers()  # started in its place
        assert after != ahead
    finally:
        pdfguard.warm(0)
    assert wait_until(lambda: footprint(after) == 0, seconds=1)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="the platform has no os.fork")
def test_a_forked_process_leaves_its_parents_idle_workers_alone(pdf: Pdfs) -> None:
    pdfguard.warm(1)
    try:
        (ahead,) = workers()
        child = os.fork()
        if child == 0:
            try:
                with pdfguard.open(pdf("report")) as document:
                    os._exit(0 if document.worker_pid != ahead else 1)
            finally:
                os._exit(2)  # failed some other way
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        with pdfguard.open(pdf("report")) as document:
            assert document.worker_pid == ahead
            assert document.guard.text(0) == "Page one of the report"
    finally:
        pdfguard.warm(0)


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
    monkeypatch.setattr(_process, "POLL_S", 60)  # every reply comes before the first sample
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
        patch.setattr(_session, "SharedMemory", full)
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


@pytest.mark.skipif(sys.platform == "win32", reason="Windows removes no file that a process has open")
def test_a_file_gone_before_a_new_worker_opens_it_is_the_usual_error(pdf: Pdfs, tmp_path: Path) -> None:
    file = Path(shutil.copy(pdf("report"), tmp_path))
    # Any worker holds more than 1 MiB: the next call replaces it, and the new one opens the file again.
    with pdfguard.open(file, limits=pdfguard.Limits(recycle_mib=1)) as document:
        file.unlink()
        with pytest.raises(FileNotFoundError):
            document.guard.text(0)
