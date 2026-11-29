"""The worker processes, as the calling process sees them: starting one, a request to it held to a deadline
and a memory limit, and the spare workers that `set_spare_workers` keeps started for the documents opened next.

Nothing here imports pypdfium2, so PDFium is never loaded into the calling process.
"""

import atexit
import multiprocessing
import operator
import os
import signal
import subprocess
import sys
import threading
import time
import weakref
from collections import deque
from contextlib import suppress

from pdfguard._cap import MemoryCap
from pdfguard._errors import Crashed, MemoryExceeded, TimedOut, WorkerLost
from pdfguard._footprint import footprint
from pdfguard._wire import Channel

_POLL_S = 0.02  # between the watchdog's looks at a busy worker's memory and deadline
_MIB = 2**20
# How long a worker's watchdog thread outlasts its last request. A process with no thread of pdfguard's running
# forks without Python's warning about threads, as one holding only spares or idle documents then does.
_IDLE_S = 1.0


class WorkerProcess:
    """A running worker, the channel to it, and the watchdog thread that holds each request to its limits."""

    def __init__(self) -> None:
        ours, theirs = multiprocessing.Pipe()
        handle = theirs.fileno()
        python, environment = _python()
        # -P: the working directory is not a place to import from.
        command = [python, "-P", "-m", "pdfguard._worker", str(handle)]
        # The worker reads its standard input to learn that the calling process
        # is gone: this process holds the other end and never writes to it.
        try:
            if sys.platform == "win32":
                # Windows hands a child only the handles that are inheritable and listed.
                os.set_handle_inheritable(handle, True)
                startup, fds = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [handle]}), ()
            else:
                startup, fds = None, (handle,)
            self.process = subprocess.Popen(
                command,
                env=environment,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                startupinfo=startup,
                pass_fds=fds,
            )
        except BaseException:
            ours.close()
            raise
        finally:
            theirs.close()
        self.channel: Channel = ours
        self.footprint = 0  # bytes, as last sampled
        try:
            self._cap = MemoryCap(self.process.pid)
        except BaseException:
            ours.close()
            with self.process:  # which closes its standard input and waits for it
                self.process.kill()
            raise
        self._watch = threading.Condition()
        self._watched_limits: tuple[float, int] | None = None
        self._kill_reason: WorkerLost | None = None
        self._watchdog_running = False
        self._ended = False
        _workers.add(self)

    def request(
        self, messages: list[bytes | memoryview], deadline: float, memory_bytes: int, read_limit_bytes: int
    ) -> bytes:
        """The worker's reply to `messages`, of at most `read_limit_bytes`. A
        worker that runs past `deadline`, or holds more than `memory_bytes` or
        is known to have been refused more, is killed, and raises `TimedOut` or
        `MemoryExceeded`; one that dies, or whose reply is longer, raises
        `Crashed`. The limits hold from the first byte sent to the last
        received, while either side is still writing. No worker outlives an
        exception from here."""
        try:
            self._cap.limit(memory_bytes)
            self._watch_request(deadline, memory_bytes)
            try:
                # Blocking: a worker the watchdog kills closes the channel, which ends a send or a receive.
                for message in messages:
                    self.channel.send_bytes(message)
                reply = self.channel.recv_bytes(read_limit_bytes)
                self._unwatch()  # the limits hold for a reply too, however soon it comes
            except (EOFError, OSError):
                # The channel closed under us, or carried a reply over the size limit.
                self._unwatch()  # a limit the worker passed is why, if it passed one
                raise self._loss(memory_bytes) from None
        except BaseException:
            self.kill()
            raise
        return reply

    def _watch_request(self, deadline: float, memory_bytes: int) -> None:
        """Have the watchdog hold the request about to be made to its limits, starting the watchdog if it has ended."""
        with self._watch:
            self._watched_limits = deadline, memory_bytes
            if self._watchdog_running:
                self._watch.notify()
            else:
                self._watchdog_running = True
                threading.Thread(target=self._watchdog, name="pdfguard watchdog", daemon=True).start()

    def _loss(self, memory_bytes: int) -> WorkerLost:
        """Why the worker closed the channel, or sent a reply that could not be read, where no limit it passed by the
        last sample is why."""
        try:
            status = self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            return Crashed("the worker sent a reply that could not be read")
        if self._cap.has_refused():
            return _refused(memory_bytes)  # it died of the memory it was refused
        if status < 0:
            return Crashed(f"the worker was killed by {signal.Signals(-status).name}")
        return Crashed(f"the worker exited with status {status}")

    def _unwatch(self) -> None:
        """Stop watching the request, and raise the limit the worker passed, if it passed one by now."""
        with self._watch:
            limits, self._watched_limits = self._watched_limits, None
            # None: the watchdog has killed the worker already, and left the reason.
            lost = self._kill_reason if limits is None else self._passed(*limits)
            self._kill_reason = None
        if lost is not None:
            raise lost

    def _passed(self, deadline: float, memory_bytes: int) -> WorkerLost | None:
        """The limit the worker has passed, if any, as the error it raises."""
        self.footprint = footprint(self.process.pid)
        if self.footprint > memory_bytes:
            held = self.footprint // _MIB
            return MemoryExceeded(f"the worker held {held:,} MiB, over the limit of {memory_bytes // _MIB:,} MiB")
        # A worker refused memory may go on without it, and answer with less than was asked.
        if self._cap.has_refused():
            return _refused(memory_bytes)
        if time.monotonic() > deadline:
            return TimedOut("no answer within the time limit")
        return None

    def _watchdog(self) -> None:
        """Kill the worker once it passes a limit of the request under watch, until the worker is ended or no
        request has come for `_IDLE_S`."""
        with self._watch:
            while not self._ended:
                if self._watched_limits is None:
                    if not self._watch.wait_for(lambda: self._watched_limits is not None or self._ended, _IDLE_S):
                        break
                elif (lost := self._passed(*self._watched_limits)) is None:
                    self._watch.wait(_POLL_S)
                else:
                    self._watched_limits, self._kill_reason = None, lost
                    self.process.kill()
            self._watchdog_running = False

    def kill(self) -> None:
        """End the worker now; a second call does nothing. The worker holds nothing that needs a clean exit."""
        with self._watch:
            self._ended = True
            self._watch.notify()
        try:
            self.process.kill()
            self.process.wait()
        finally:
            self._cap.close()
            self.close_pipes()

    def close_pipes(self) -> None:
        """Close this process's ends of the channel and of the worker's standard input."""
        self.channel.close()
        assert self.process.stdin is not None  # a pipe, by the way the process was started
        self.process.stdin.close()


def _refused(memory_bytes: int) -> MemoryExceeded:
    return MemoryExceeded(f"the worker was refused memory past the limit of {memory_bytes // _MIB:,} MiB")


_workers: "weakref.WeakSet[WorkerProcess]" = weakref.WeakSet()  # every worker started, until it is collected
_spares: deque[WorkerProcess] = deque()  # started and idle, oldest first, for the documents opened next
_spares_wanted = 0
_spares_lock = threading.Lock()


def set_spare_workers(count: int) -> None:
    """Keep `count` spare workers from now on: workers started and idle, for the documents opened next.

    A document then takes a spare instead of starting its own worker, when it
    is opened and when it replaces a worker it lost, and another spare is
    started in its place. Starting a worker is most of what a small document
    costs, and this has it done ahead, on a processor that would otherwise be
    idle; it is no less work. `set_spare_workers(0)` ends the spares, and is
    how pdfguard starts.
    """
    global _spares_wanted
    count = operator.index(count)
    if count < 0:
        raise ValueError("count must not be negative")
    with _spares_lock:
        _spares_wanted = count
        while len(_spares) > count:
            _spares.pop().kill()
        _top_up()


def take_worker() -> WorkerProcess:
    """A worker for a document: the oldest spare that `set_spare_workers` had started, or a new one."""
    with _spares_lock:
        worker = None
        while _spares and worker is None:
            spare = _spares.popleft()
            if spare.process.poll() is None:
                worker = spare
            else:
                spare.kill()
        # A spare that cannot be started is no failure of the document's.
        with suppress(OSError):
            _top_up()
    return worker or WorkerProcess()


def _top_up() -> None:
    while len(_spares) < _spares_wanted:
        _spares.append(WorkerProcess())


def _forget_workers() -> None:
    """In a forked process, let go of the parent's workers, which it goes on using: forget its spares, and close
    this process's copies of every worker's pipes, so that a worker still ends with the parent."""
    global _spares_lock, _spares_wanted
    _spares_lock = threading.Lock()  # another thread may have held it at the fork
    for worker in _workers:
        worker.close_pipes()
    _spares.clear()
    _spares_wanted = 0


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_workers)
atexit.register(set_spare_workers, 0)


def _python() -> tuple[str, dict[str, str] | None]:
    """The interpreter to start a worker with, and the environment to start it
    in, or None for this process's own.

    In a virtual environment on Windows, sys.executable is a launcher that runs
    the interpreter as a child of its own: a second process, whose memory the
    limit would never see. As multiprocessing does there, start the interpreter
    itself and tell it which environment it belongs to.
    """
    base = getattr(sys, "_base_executable", None) or sys.executable
    if sys.platform == "win32" and os.path.normcase(base) != os.path.normcase(sys.executable):
        return base, {**os.environ, "__PYVENV_LAUNCHER__": sys.executable}
    return sys.executable, None
