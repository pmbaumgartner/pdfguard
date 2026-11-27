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
from pdfguard import _document, _process
from pdfguard._footprint import footprint

Pdfs = Callable[[str], Path]
# Killed, not segfaulted: a SIGSEGV would have macOS file a crash report for each run.
# Windows has no SIGKILL, and ends the process for any signal it is given.
STOP = signal.SIGTERM if sys.platform == "win32" else signal.SIGKILL


def workers() -> set[int]:
    """The process IDs of the pdfguard workers this process has running."""
    found = set()
    for child in psutil.Process().children():
        # Windows can still list a worker a moment after it has exited, with no command line to read.
        with suppress(psutil.NoSuchProcess):
            if "pdfguard._worker" in child.cmdline():
                found.add(child.pid)
    return found


def wait_until(condition: Callable[[], bool], seconds: float) -> bool:
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > end:
            return False
        time.sleep(0.01)
    return True


def test_a_page_over_the_memory_limit_fails_and_the_rest_reads(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("explosive"), limits=pdfguard.Limits(memory_mib=256)) as document:
        for read in (document.render, document.text):
            with pytest.raises(pdfguard.MemoryExceeded) as failure:
                read(1)
            assert failure.value.index == 1
        assert document.text(2) == "After"


def test_a_render_stopped_by_a_limit_keeps_what_was_drawn(pdf: Pdfs) -> None:
    # The band is drawn at once, and the images below it take seconds.
    with pdfguard.open(pdf("gallery"), limits=pdfguard.Limits(timeout_s=2)) as document:
        partial = document.render(0, partial=True)
    assert not partial.complete
    assert (partial.width, partial.height, partial.color) == (612, 792, "gray")
    assert partial.data[10 * 612 + 300] == 0  # the band
    assert partial.data[100 * 612 + 600] == 255  # the margin beside the images, where nothing is drawn


def test_a_render_stopped_before_it_draws_keeps_nothing(pdf: Pdfs) -> None:
    limits = pdfguard.Limits(memory_mib=256)
    with pdfguard.open(pdf("explosive"), limits=limits) as document, pytest.raises(pdfguard.MemoryExceeded):
        document.render(1, partial=True)  # stopped while the page loads


def test_a_page_over_the_time_limit_fails_on_time_and_the_rest_reads(pdf: Pdfs) -> None:
    # A spare replaces the lost worker: starting one within the second's limit is not what is tested, and on a
    # busy machine takes some of it.
    pdfguard.warm(1)
    try:
        with pdfguard.open(pdf("gallery"), limits=pdfguard.Limits(timeout_s=1)) as document:
            started = time.monotonic()
            with pytest.raises(pdfguard.TimedOut) as failure:
                document.render(0)
            assert time.monotonic() - started < 2
            assert failure.value.index == 0
            assert document.text(1) == "After"
    finally:
        pdfguard.warm(0)


def test_a_request_the_worker_stops_reading_fails_on_time(pdf: Pdfs) -> None:
    document = pdfguard.open(pdf("report"), limits=pdfguard.Limits(timeout_s=1))
    make = document.pdfium.PdfDocument
    (worker,) = document.worker_pids
    psutil.Process(worker).suspend()  # it reads no more, and the pipe fills long before the request is sent
    failures: list[pdfguard.PdfError] = []

    def request() -> None:
        try:
            make(bytes(2**24))
        except pdfguard.PdfError as error:
            failures.append(error)

    # A daemon, joined with a timeout: a request that never ends fails the test without holding up the run. The
    # document is closed only once it has ended, since closing waits for it.
    thread = threading.Thread(target=request, daemon=True)
    started = time.monotonic()
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive(), "the request outlived its time limit"
    assert time.monotonic() - started < 2
    (failure,) = failures
    assert isinstance(failure, pdfguard.TimedOut)
    document.close()


@pytest.mark.parametrize(
    "idle_s",
    [_process.POLL_S * 10, _process.IDLE_S * 1.5],
    ids=["between-calls", "past-the-watchdogs-idle-time"],
)
def test_a_call_after_the_worker_was_idle_fails_on_time(pdf: Pdfs, idle_s: float) -> None:
    document = pdfguard.open(pdf("report"), limits=pdfguard.Limits(timeout_s=1))
    time.sleep(idle_s)
    (worker,) = document.worker_pids
    psutil.Process(worker).suspend()  # it answers nothing: only the time limit can end the call
    failures: list[pdfguard.PdfError] = []

    def request() -> None:
        try:
            document.pdf.get_page_size(0)
        except pdfguard.PdfError as error:
            failures.append(error)

    # A daemon, joined with a timeout: a call that never ends fails the test without holding up the run. The
    # document is closed only once it has ended, since closing waits for it.
    thread = threading.Thread(target=request, daemon=True)
    started = time.monotonic()
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive(), "the call outlived its time limit"
    assert time.monotonic() - started < 2
    (failure,) = failures
    assert isinstance(failure, pdfguard.TimedOut)
    document.close()


def test_a_worker_that_crashes_fails_its_page_and_the_rest_reads(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("gallery"), limits=pdfguard.Limits(timeout_s=60)) as document:
        failures = []

        def render() -> None:
            try:
                document.render(0)
            except pdfguard.PdfError as error:
                failures.append(error)

        (worker,) = document.worker_pids
        thread = threading.Thread(target=render)
        thread.start()
        time.sleep(1)  # into the render: past the band, among the images
        os.kill(worker, STOP)
        thread.join()
        (failure,) = failures
        assert isinstance(failure, pdfguard.Crashed)
        assert document.text(1) == "After"


def test_a_document_with_two_workers_reads_a_page_while_another_is_drawn(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("gallery"), limits=pdfguard.Limits(timeout_s=60), workers=2) as document:

        def render() -> None:
            with suppress(pdfguard.PdfError):  # its worker is killed below
                document.render(0)

        thread = threading.Thread(target=render)
        thread.start()
        time.sleep(0.3)  # into the render, which takes seconds
        assert document.text(1) == "After"
        assert thread.is_alive()  # read beside the render, not after it
        first, second = document.worker_pids
        os.kill(first, STOP)
        thread.join()
    assert wait_until(lambda: footprint(second) == 0, seconds=1)  # closing the document ends every worker


def test_closing_a_document_ends_the_wait_of_every_thread_waiting_for_a_worker(pdf: Pdfs) -> None:
    document = pdfguard.open(pdf("gallery"), limits=pdfguard.Limits(timeout_s=1), workers=2)
    closed: list[ValueError] = []

    def render() -> None:
        with suppress(pdfguard.PdfError):  # past the time limit
            document.render(0)

    def text() -> None:
        try:
            document.text(1)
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


def test_a_page_waiting_for_a_worker_takes_the_first_one_let_go(pdf: Pdfs) -> None:
    # Closed only once every call has ended, since closing waits for them: a call that never ends fails the test
    # without holding up the run.
    document = pdfguard.open(pdf("report"), limits=pdfguard.Limits(timeout_s=30), workers=2)
    (first,) = document.worker_pids

    def through_pdf() -> None:
        with suppress(pdfguard.Crashed):  # its worker is killed below
            document.pdf.get_page_size(0)

    psutil.Process(first).suspend()
    # Daemons: a thread that never returns fails the test without holding up the end of the run.
    held = threading.Thread(target=through_pdf, daemon=True)
    held.start()
    time.sleep(0.3)  # the call through `pdf` holding the first worker
    assert document.text(1) == "Page two of the report"  # through a second
    _, second = document.worker_pids
    psutil.Process(second).suspend()
    texts: list[str] = []
    reads = [threading.Thread(target=lambda: texts.append(document.text(1)), daemon=True) for _ in range(2)]
    reads[0].start()
    time.sleep(0.3)  # holding the second worker
    reads[1].start()
    time.sleep(0.3)  # waiting, with both workers held
    psutil.Process(second).resume()
    for thread in reads:
        thread.join(timeout=5)
    assert texts == ["Page two of the report"] * 2
    assert held.is_alive()  # the second read did not wait for the call through `pdf`
    os.kill(first, STOP)
    held.join(timeout=5)
    assert not held.is_alive()
    document.close()


def test_a_document_takes_a_spare_worker(pdf: Pdfs) -> None:
    pdfguard.warm(1)
    try:
        (spare,) = workers()
        with pdfguard.open(pdf("report")) as document:
            assert document.worker_pids == (spare,)
            assert document.text(0) == "Page one of the report"
        (after,) = workers()  # started in its place
        assert after != spare
    finally:
        pdfguard.warm(0)
    assert wait_until(lambda: footprint(after) == 0, seconds=1)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="the platform has no os.fork")
def test_a_forked_process_leaves_its_parents_spare_workers_alone(pdf: Pdfs) -> None:
    pdfguard.warm(1)
    try:
        (spare,) = workers()
        child = os.fork()
        if child == 0:
            try:
                with pdfguard.open(pdf("report")) as document:
                    os._exit(0 if document.worker_pids != (spare,) else 1)
            finally:
                os._exit(2)  # failed some other way
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        with pdfguard.open(pdf("report")) as document:
            assert document.worker_pids == (spare,)
            assert document.text(0) == "Page one of the report"
    finally:
        pdfguard.warm(0)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="the platform has no os.fork")
def test_the_worker_ends_with_its_parent_while_a_process_forked_from_it_lives_on(pdf: Pdfs) -> None:
    script = (
        "import os, sys, time, pdfguard\n"
        "document = pdfguard.open(sys.argv[1])\n"
        "child = os.fork()\n"
        "if child == 0:\n"
        "    time.sleep(60)\n"
        "    os._exit(0)\n"
        "print(child, *document.worker_pids, flush=True)\n"
        "time.sleep(60)\n"
    )
    parent = subprocess.Popen([sys.executable, "-c", script, pdf("report")], stdout=subprocess.PIPE, text=True)
    assert parent.stdout is not None
    child, worker = map(int, parent.stdout.readline().split())
    try:
        parent.kill()
        parent.wait()
        assert wait_until(lambda: footprint(worker) == 0, seconds=3)
    finally:
        os.kill(child, signal.SIGKILL)


def test_a_document_given_as_bytes_is_not_counted_twice_against_the_recycle_limit(pdf: Pdfs) -> None:
    # A worker holds the document once, opened; counted again as the request that brought it, it is recycled
    # after every call.
    data = pdf("report").read_bytes() + b"%" * (128 * 2**20) + b"\n"
    with pdfguard.open(data, limits=pdfguard.Limits(recycle_mib=224)) as document:
        worker = document.worker_pids
        for _ in range(2):
            assert document.text(0) == "Page one of the report"
        assert document.worker_pids == worker


def test_the_worker_ends_when_its_parent_is_killed_mid_call(pdf: Pdfs) -> None:
    script = (
        "import sys, pdfguard\n"
        "document = pdfguard.open(sys.argv[1], limits=pdfguard.Limits(timeout_s=60))\n"
        "print(*document.worker_pids, flush=True)\n"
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


@pytest.mark.memory_sampled
def test_a_reply_before_the_first_sample_is_held_to_the_memory_limit(
    pdf: Pdfs, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_process, "POLL_S", 60)  # every reply comes before the first sample
    # Any worker holds more than 1 MiB.
    with pytest.raises(pdfguard.MemoryExceeded):
        pdfguard.open(pdf("report"), limits=pdfguard.Limits(memory_mib=1))


@pytest.mark.memory_capped
def test_a_worker_refused_memory_between_samples_fails_its_page_and_the_rest_reads(
    pdf: Pdfs, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_process, "footprint", lambda pid: 0)  # sampling never stops it: only the OS can
    with pdfguard.open(pdf("explosive"), limits=pdfguard.Limits(memory_mib=256)) as document:
        with pytest.raises(pdfguard.MemoryExceeded):
            document.text(1)
        assert document.text(2) == "After"


def test_a_bitmap_that_finds_no_shared_memory_fails_and_the_document_reads_on(
    pdf: Pdfs, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = pdfguard.open(pdf("drawing"))
    document.render(0)

    def full(*arguments: object, **keywords: object) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(_document, "SharedMemory", full)
        with pytest.raises(OSError):
            document.render(0)
    assert document.render(0).width == 100
    document.close()


def test_closing_a_document_ends_its_worker(pdf: Pdfs) -> None:
    document = pdfguard.open(pdf("report"))
    (worker,) = document.worker_pids
    document.close()
    # Windows keeps a process that has exited on its books for a moment.
    assert wait_until(lambda: footprint(worker) == 0, seconds=1)
    with pytest.raises(ValueError):
        document.text(0)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="the platform has no os.fork")
def test_a_forked_process_can_neither_read_its_parents_document_nor_close_it(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("drawing")) as document:
        child = os.fork()
        if child == 0:
            try:
                document.text(0)
            except RuntimeError:
                document.close()
                os._exit(0)
            finally:
                os._exit(1)  # read, or failed some other way
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        assert document.render(0, dpi=144).width == 200


@pytest.mark.parametrize(
    ("limits", "error"),
    [
        ({"timeout_s": 0}, ValueError),
        ({"memory_mib": 1.5}, TypeError),
        ({"recycle_mib": 0}, ValueError),
        ({"memory_mib": 256, "recycle_mib": 256}, ValueError),  # the memory limit would always stop it first
    ],
)
def test_limits_that_cannot_be_held_to_are_refused(limits: dict[str, float], error: type[Exception]) -> None:
    with pytest.raises(error):
        pdfguard.Limits(**limits)  # ty: ignore[invalid-argument-type]


def test_a_page_with_more_text_than_the_limit_fails(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("report"), limits=pdfguard.Limits(max_text_chars=10)) as document:
        with pytest.raises(pdfguard.TextTooLong) as failure:
            document.text(0)
        assert failure.value.index == 0
    text = "Page one of the report"
    with pdfguard.open(pdf("report"), limits=pdfguard.Limits(max_text_chars=len(text))) as document:
        assert document.text(0) == text  # at the limit, not over it


def test_a_document_that_needs_a_password_is_encrypted(encrypted: Path) -> None:
    with pytest.raises(pdfguard.Encrypted) as failure:
        pdfguard.open(encrypted)
    assert failure.value.index is None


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
            document.text(0)
