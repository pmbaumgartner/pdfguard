"""The calling process's side: starts the worker, holds it to the limits, and raises its failures.

Nothing here imports pypdfium2, so PDFium is never loaded into the calling process.
"""

import errno
import json
import math
import multiprocessing
import operator
import os
import signal
import subprocess
import sys
import threading
import time
import weakref
from dataclasses import dataclass, field
from multiprocessing.shared_memory import SharedMemory
from typing import Any, Literal, Self

from pdfguard._footprint import footprint
from pdfguard._wire import Channel

type Color = Literal["gray", "rgb"]

MIB = 2**20
CHANNELS = {"gray": 1, "rgb": 3}
POLL_S = 0.02  # between looks at a busy worker's memory and deadline
OUTLINE_LIMIT = 10_000  # outline items read at most
REPLY_LIMIT = 64 * MIB  # bytes of one reply accepted from the worker


@dataclass(frozen=True, kw_only=True)
class Limits:
    """What reading one document may cost.

    `timeout_s` is the longest any one call may take, and `memory_mib` the most
    its worker process may hold; a call that passes either fails, and the
    worker is replaced. Memory is sampled, so a worker can pass the limit by
    what it allocates between two samples before it is stopped.

    A worker keeps some memory from every page it has read. Between calls, one
    holding more than `recycle_mib` (half of `memory_mib` unless given) is
    replaced, so a long document doesn't creep up to the limit.

    `max_pixels` bounds a rendered bitmap: a render that asks for more gets a
    smaller bitmap of the same shape. `max_text_chars` bounds one page's text:
    a page with more fails.
    """

    timeout_s: float = 10.0
    memory_mib: int = 1024
    recycle_mib: int | None = None
    max_pixels: int = 16_000_000
    max_text_chars: int = 1_000_000

    def __post_init__(self) -> None:
        for name in ("timeout_s", "memory_mib", "max_pixels", "max_text_chars"):
            if not getattr(self, name) > 0:
                raise ValueError(f"{name} must be positive")
        if self.recycle_mib is not None and not self.recycle_mib > 0:
            raise ValueError("recycle_mib must be positive")


class PdfError(Exception):
    """A document or page that could not be read. `page` is the page's index,
    or None when the failure is the document's."""

    def __init__(self, detail: str, page: int | None = None) -> None:
        super().__init__(detail)
        self.page = page


class Timeout(PdfError):
    """The call ran past `Limits.timeout_s`."""


class MemoryExceeded(PdfError):
    """The worker held more than `Limits.memory_mib`."""


class Crashed(PdfError):
    """The worker process died: PDFium crashed, or something outside killed it."""


class Encrypted(PdfError):
    """The document needs a password, or another one, or uses encryption PDFium doesn't support."""


class Damaged(PdfError):
    """PDFium could not read the document or the page."""


class TextTooLong(PdfError):
    """The page has more text than `Limits.max_text_chars`."""


@dataclass(frozen=True)
class Info:
    """What a document says about itself. `pdf_version` is "1.7" for PDF 1.7, or
    None if the file doesn't say. `metadata` holds the entries of the
    information dictionary that are set (Title, Author, CreationDate, ...)."""

    page_count: int
    pdf_version: str | None
    metadata: dict[str, str]
    tagged: bool


@dataclass(frozen=True)
class OutlineItem:
    """A bookmark: its depth, from 0, its title, and the index of the page it
    opens, or None if it opens none."""

    level: int
    title: str
    page: int | None


@dataclass(frozen=True)
class Bitmap:
    """A page drawn on white: `height` rows of `width` pixels, top row first,
    with no padding between rows. A "gray" pixel is one byte; an "rgb" pixel is
    three, red first."""

    width: int
    height: int
    color: Color
    data: bytes = field(repr=False)


class _Stopped(Exception):
    """The worker is gone: killed for a limit ("timeout", "memory"), or dead by itself ("crash")."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


class _WorkerProcess:
    """A running worker and the channel to it."""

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
                startup = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [handle]})
                self.process = subprocess.Popen(
                    command, env=environment, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, startupinfo=startup
                )
            else:
                self.process = subprocess.Popen(
                    command, env=environment, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, pass_fds=(handle,)
                )
        except BaseException:
            ours.close()
            raise
        finally:
            theirs.close()
        self.channel: Channel = ours
        self.footprint = 0  # bytes, as last sampled

    def request(self, message: dict[str, Any], deadline: float, memory: int) -> dict[str, Any]:
        """The worker's reply to `message`. A worker that runs past `deadline`
        or holds more than `memory` bytes is killed; then, or if it dies,
        raises `_Stopped`. No worker outlives an exception from here."""
        try:
            try:
                self.channel.send_bytes(json.dumps(message).encode())
                while not self.channel.poll(POLL_S):
                    self.footprint = footprint(self.process.pid)
                    if self.footprint > memory:
                        raise _Stopped("memory")
                    if time.monotonic() > deadline:
                        raise _Stopped("timeout")
                reply = json.loads(self.channel.recv_bytes(REPLY_LIMIT))
            except (EOFError, OSError):
                # The channel closed under us, or carried a reply over the size limit.
                try:
                    status = self.process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    raise _Stopped("crash", "sent a reply that could not be read") from None
                if status < 0:
                    raise _Stopped("crash", f"was killed by {signal.Signals(-status).name}") from None
                raise _Stopped("crash", f"exited with status {status}") from None
        except BaseException:
            self.kill()
            raise
        self.footprint = footprint(self.process.pid)
        return reply

    def kill(self) -> None:
        """End the worker now; a second call does nothing. The worker holds nothing that needs a clean exit."""
        self.process.kill()
        self.process.wait()
        self.channel.close()
        assert self.process.stdin is not None  # a pipe, by the way the process was started
        self.process.stdin.close()


class _Resources:
    """What a document holds outside this process's own memory, so it can be
    released when the document is collected without having been closed."""

    def __init__(self) -> None:
        self.worker: _WorkerProcess | None = None
        self.segment: SharedMemory | None = None  # where the worker draws bitmaps
        self.closed = False

    def close(self) -> None:
        self.closed = True
        if self.worker is not None:
            self.worker.kill()
            self.worker = None
        if self.segment is not None:
            self.segment.close()
            self.segment.unlink()
            self.segment = None


class Document:
    """An open PDF, read through a worker process of its own.

    Every method that reads the file raises a `PdfError` when the document or
    page cannot be read within the limits; the document stays usable, and the
    next call starts a fresh worker if the last one was lost. Pages are numbered
    from 0. A document may be shared between threads, which take turns.
    """

    info: Info

    def __init__(self, path: str | os.PathLike[str], *, password: str | None = None, limits: Limits | None = None):
        self._path = os.path.abspath(os.fspath(path))
        self._password = password
        self._limits = limits or Limits()
        recycle = self._limits.recycle_mib
        self._recycle = (self._limits.memory_mib // 2 if recycle is None else recycle) * MIB
        self._lock = threading.Lock()
        self._resources = _Resources()
        self._finalizer = weakref.finalize(self, self._resources.close)
        # A file that cannot be read at all is the caller's error, not the document's.
        with open(self._path, "rb"):
            pass
        try:
            with self._lock:
                self._worker(self._deadline())
        except BaseException:
            self._resources.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exception: object) -> None:
        self.close()

    def __len__(self) -> int:
        return self.info.page_count

    def close(self) -> None:
        """End the worker. Reading a closed document raises ValueError."""
        with self._lock:
            self._resources.close()

    @property
    def worker_pid(self) -> int | None:
        """The process ID of the worker now serving this document, or None between workers."""
        worker = self._resources.worker
        return None if worker is None else worker.process.pid

    def page_size(self, index: int) -> tuple[float, float]:
        """The page's width and height in points (1/72 inch), as it is displayed. Does not read the page's content."""
        index = self._index(index)
        with self._lock:
            return self._page_size(index, self._deadline())

    def page_label(self, index: int) -> str:
        """The page's label, such as "iv" or "A-3"; empty if the document gives none."""
        index = self._index(index)
        with self._lock:
            return self._call(index, self._deadline(), "page_label", index=index)["label"]

    def outline(self) -> list[OutlineItem]:
        """The document's bookmarks in reading order, at most 10,000 of them and 15 levels deep."""
        with self._lock:
            items = self._call(None, self._deadline(), "outline", limit=OUTLINE_LIMIT)["items"]
        return [OutlineItem(level, title, page) for level, title, page in items]

    def text(self, index: int) -> str:
        """The page's text, in the order PDFium reads it."""
        index = self._index(index)
        with self._lock:
            return self._call(index, self._deadline(), "text", index=index, max_chars=self._limits.max_text_chars)[
                "text"
            ]

    def render(
        self, index: int, *, dpi: float | None = None, max_edge: int | None = None, color: Color = "gray"
    ) -> Bitmap:
        """The page as a bitmap, at `dpi` pixels per inch or with its longer edge
        `max_edge` pixels; 72 dpi if neither is given. A bitmap that would pass
        `Limits.max_pixels` comes back smaller, in the same shape."""
        if dpi is not None and max_edge is not None:
            raise ValueError("give dpi or max_edge, not both")
        if dpi is not None and not dpi > 0:
            raise ValueError("dpi must be positive")
        if max_edge is not None and max_edge < 1:
            raise ValueError("max_edge must be at least 1")
        if color not in CHANNELS:
            raise ValueError(f"color must be one of {sorted(CHANNELS)}")
        index = self._index(index)
        with self._lock:
            deadline = self._deadline()
            points = self._page_size(index, deadline)
            if not all(math.isfinite(edge) and edge > 0 for edge in points):
                raise Damaged(f"the page's size is {points[0]} x {points[1]} points", index)
            scale = (72.0 if dpi is None else dpi) / 72 if max_edge is None else max_edge / max(points)
            width, height = _pixels(points, scale, self._limits.max_pixels)
            size = width * height * CHANNELS[color]
            segment = self._segment(size)
            self._call(
                index, deadline, "render", index=index, width=width, height=height, color=color, segment=segment.name
            )
            pixels = segment.buf
            assert pixels is not None  # None only once the segment is closed
            return Bitmap(width, height, color, bytes(pixels[:size]))

    def _index(self, index: int) -> int:
        index = operator.index(index)
        if not 0 <= index < self.info.page_count:
            raise IndexError(f"page index {index} is out of range: the document has {self.info.page_count} pages")
        return index

    def _deadline(self) -> float:
        return time.monotonic() + self._limits.timeout_s

    def _page_size(self, index: int, deadline: float) -> tuple[float, float]:
        width, height = self._call(index, deadline, "page_size", index=index)["size"]
        return width, height

    def _segment(self, size: int) -> SharedMemory:
        """A shared memory segment of at least `size` bytes, kept for the next bitmap."""
        resources = self._resources
        if resources.segment is None or resources.segment.size < size:
            if resources.segment is not None:
                resources.segment.close()
                resources.segment.unlink()
            resources.segment = SharedMemory(create=True, size=size)
        return resources.segment

    def _worker(self, deadline: float) -> _WorkerProcess:
        """A worker with this document open: the one from the last call, or a
        new one if that was lost, has died since, or holds too much to keep."""
        resources = self._resources
        if resources.closed:
            raise ValueError("the document is closed")
        worker = resources.worker
        if worker is not None and (worker.process.poll() is not None or worker.footprint > self._recycle):
            worker.kill()
            worker = resources.worker = None
        if worker is None:
            worker = resources.worker = _WorkerProcess()
            try:
                opened = self._request(
                    worker, None, deadline, {"op": "open", "path": self._path, "password": self._password}
                )
            except BaseException:
                # A worker without the document open can answer nothing else.
                worker.kill()
                resources.worker = None
                raise
            version = opened["pdf_version"]
            self.info = Info(
                page_count=opened["page_count"],
                pdf_version=None if version is None else f"{version // 10}.{version % 10}",
                metadata=opened["metadata"],
                tagged=opened["tagged"],
            )
        return worker

    def _call(self, page: int | None, deadline: float, op: str, **arguments: Any) -> dict[str, Any]:
        return self._request(self._worker(deadline), page, deadline, {"op": op, **arguments})

    def _request(
        self, worker: _WorkerProcess, page: int | None, deadline: float, message: dict[str, Any]
    ) -> dict[str, Any]:
        limits = self._limits
        try:
            reply = worker.request(message, deadline, limits.memory_mib * MIB)
        except BaseException as error:
            self._resources.worker = None  # request() has ended it
            if not isinstance(error, _Stopped):
                raise
            if error.reason == "timeout":
                raise Timeout(f"no answer within {limits.timeout_s:g} s", page) from None
            if error.reason == "memory":
                raise MemoryExceeded(f"the worker held more than {limits.memory_mib} MiB", page) from None
            raise Crashed(f"the worker {error.detail}", page) from None
        kind = reply.get("error")
        if kind is None:
            return reply
        if kind == "unreadable":
            raise OSError(reply["errno"] or errno.EIO, reply["detail"], self._path)
        raise {"encrypted": Encrypted, "damaged": Damaged, "text_too_long": TextTooLong}[kind](reply["detail"], page)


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


def _pixels(points: tuple[float, float], scale: float, max_pixels: int) -> tuple[int, int]:
    """The bitmap size for a page of `points` at `scale` pixels per point, shrunk to fit `max_pixels`."""
    width_pt, height_pt = points
    scale = min(scale, math.sqrt(max_pixels / (width_pt * height_pt)))
    width, height = max(1, round(width_pt * scale)), max(1, round(height_pt * scale))
    # Rounding, or an edge held at one pixel, can still leave the product over.
    if width * height > max_pixels:
        if width >= height:
            width = max(1, max_pixels // height)
        else:
            height = max(1, max_pixels // width)
    return width, height
