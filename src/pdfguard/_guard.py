"""The calling process's side: starts the worker, holds it to the limits, and raises its failures.

Nothing here imports pypdfium2, so PDFium is never loaded into the calling process.
"""

import ctypes
import errno
import io
import math
import multiprocessing
import operator
import os
import pickle
import signal
import subprocess
import sys
import threading
import time
import weakref
from collections import deque
from dataclasses import dataclass, field
from multiprocessing.shared_memory import SharedMemory
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Self, cast

from pdfguard._footprint import footprint
from pdfguard._wire import PDF, PDFIUM, READER, Channel

if TYPE_CHECKING:
    import numpy
    from PIL import Image
    from pypdfium2 import PdfDocument

type Color = Literal["gray", "rgb"]

MIB = 2**20
CHANNELS = {"gray": 1, "rgb": 3}
WHITE = 0xFF  # every byte of a white pixel, in either color: there is no alpha
MODES = {"gray": "L", "rgb": "RGB"}  # Pillow's, by color
POLL_S = 0.02  # between looks at a busy worker's memory and deadline


@dataclass(frozen=True, kw_only=True)
class Limits:
    """What reading one document may cost.

    `timeout_s` is the longest any one call may take, and `memory_mib` the most
    its worker process may hold; a call that passes either fails, and the
    worker is replaced. Memory is sampled, so a worker can pass the limit by
    what it allocates between two samples before it is stopped.

    A worker keeps some memory from every page it has read. Between calls, one
    holding more than `recycle_mib` (half of `memory_mib` unless given) is
    replaced, so a long document doesn't creep up to the limit. One whose
    objects the caller still holds is left alone.

    `max_pixels` bounds a bitmap from `Guard.render`: a render that asks for
    more gets a smaller bitmap of the same shape. `max_text_chars` bounds the
    text of a page from `Guard.text`: a page with more fails.
    `max_result_mib` bounds what one call on pypdfium2's own API may copy back
    from the worker: a call that gives more fails.
    """

    timeout_s: float = 10.0
    memory_mib: int = 1024
    recycle_mib: int | None = None
    max_pixels: int = 16_000_000
    max_text_chars: int = 1_000_000
    max_result_mib: int = 64

    def __post_init__(self) -> None:
        for name in ("timeout_s", "memory_mib", "max_pixels", "max_text_chars", "max_result_mib"):
            if not getattr(self, name) > 0:
                raise ValueError(f"{name} must be positive")
        if self.recycle_mib is not None and not self.recycle_mib > 0:
            raise ValueError("recycle_mib must be positive")


class PdfError(Exception):
    """A document or page that could not be read. `page` is the page's index,
    or None when the failure is the document's, or came of a call on
    pypdfium2's own API.

    `partial` is what a `render` had drawn of the page when its worker was
    stopped or died, on white, as large as the bitmap would have been. It is
    None when nothing had been drawn, and from every other failure."""

    def __init__(self, detail: str, page: int | None = None) -> None:
        super().__init__(detail)
        self.page = page
        self.partial: Bitmap | None = None


class Timeout(PdfError):
    """The call ran past `Limits.timeout_s`."""


class MemoryExceeded(PdfError):
    """The worker held more than `Limits.memory_mib`."""


class Crashed(PdfError):
    """The worker process died: PDFium crashed, or something outside killed it."""


class Encrypted(PdfError):
    """The document needs a password, or another one, or uses encryption PDFium doesn't support."""


class Damaged(PdfError):
    """PDFium could not read the document or the page, or could not do what a
    call on pypdfium2's own API asked."""


class TextTooLong(PdfError):
    """The page has more text than `Limits.max_text_chars`."""


class ResultTooLarge(PdfError):
    """A call on pypdfium2's own API gave back more than `Limits.max_result_mib`."""


class Lost(PdfError):
    """The object was in a worker that has since been replaced: get another from `Document.pdf`."""


FAILURES = {"encrypted": Encrypted, "damaged": Damaged, "text_too_long": TextTooLong, "too_large": ResultTooLarge}
LOST = "the object was in a worker that is gone; get it again from the document"


@dataclass(frozen=True)
class Bitmap:
    """A page drawn on white: `height` rows of `width` pixels, top row first,
    with no padding between rows. A "gray" pixel is one byte; an "rgb" pixel is
    three, red first. `to_pil` and `to_numpy` are pypdfium2's bitmap's, and
    need Pillow and numpy."""

    width: int
    height: int
    color: Color
    data: bytes = field(repr=False)

    def to_pil(self) -> "Image.Image":
        """The bitmap as a Pillow image, in mode "L" or "RGB"."""
        from PIL import Image

        return Image.frombytes(MODES[self.color], (self.width, self.height), self.data)

    def to_numpy(self) -> "numpy.ndarray":
        """The bitmap as a numpy array of `height` rows of `width` pixels, each of
        three values for "rgb". The array reads `data` in place, and so is read-only."""
        import numpy

        channels = CHANNELS[self.color]
        shape = (self.height, self.width) if channels == 1 else (self.height, self.width, channels)
        return numpy.frombuffer(self.data, numpy.uint8).reshape(shape)


class _Stopped(Exception):
    """The worker is gone: killed for a limit ("timeout", "memory"), or dead by itself ("crash")."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


class _WorkerProcess:
    """A running worker and the channel to it."""

    def __init__(self, limits: Limits) -> None:
        ours, theirs = multiprocessing.Pipe()
        handle = theirs.fileno()
        python, environment = _python()
        result_limit = limits.max_result_mib * MIB
        # -P: the working directory is not a place to import from.
        command = [python, "-P", "-m", "pdfguard._worker", str(handle), str(result_limit)]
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
        # Bytes: the worker sends no more, unless it is broken. A page's text is
        # bounded by its own limit, at most 4 bytes a character, not by the result limit.
        self.reply_limit = max(result_limit, 4 * limits.max_text_chars) + MIB
        self.footprint = 0  # bytes, as last sampled

    def request(self, message: bytes, deadline: float, memory: int) -> bytes:
        """The worker's reply to `message`. A worker that runs past `deadline`
        or holds more than `memory` bytes is killed; then, or if it dies,
        raises `_Stopped`. No worker outlives an exception from here."""
        try:
            try:
                self.channel.send_bytes(message)
                # The limits hold for a reply too, however soon it comes.
                while True:
                    ready = self.channel.poll(POLL_S)
                    self.footprint = footprint(self.process.pid)
                    if self.footprint > memory:
                        raise _Stopped("memory")
                    if time.monotonic() > deadline:
                        raise _Stopped("timeout")
                    if ready:
                        break
                reply = self.channel.recv_bytes(self.reply_limit)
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
        self.pid = os.getpid()  # the process they belong to: a forked one has only copies of them

    def close(self) -> None:
        self.closed = True
        if os.getpid() != self.pid:
            return  # the worker and the segment are the parent's, which goes on using them
        if self.worker is not None:
            self.worker.kill()
            self.worker = None
        if self.segment is not None:
            self.segment.close()
            self.segment.unlink()
            self.segment = None


class _Held(NamedTuple):
    """Where the object behind a `Remote` is."""

    document: "Document"
    handle: int  # the worker's name for the object
    worker: int | None  # which of the document's workers holds it; None for one that every worker holds
    kind: str  # the name of its type


class Remote:
    """An object in a document's worker: the pypdfium2 module, the document as
    pypdfium2 has it, or anything a call on those gave back that could not be
    copied here.

    Reading an attribute, setting one, calling, indexing and iterating all
    happen in the worker, each as one call within the document's limits.
    """

    __slots__ = ("__weakref__", "_pdfguard")
    _pdfguard: _Held

    def __init__(self, held: _Held) -> None:
        object.__setattr__(self, "_pdfguard", held)

    def __repr__(self) -> str:
        return f"<{self._pdfguard.kind} in a pdfguard worker>"

    def __getattr__(self, name: str) -> Any:
        # Python looks special methods up on the type, never here: the ones passed on are those defined below.
        if name == "_pdfguard" or (name.startswith("__") and name.endswith("__")):
            raise AttributeError(name)
        document = self._pdfguard.document
        if name in document._methods(self):
            return lambda *arguments, **keywords: document._remote("call", self, name, arguments, keywords)
        return document._remote("get", self, name)

    def __setattr__(self, name: str, value: Any) -> None:
        self._pdfguard.document._remote("set", self, name, value)

    def __call__(self, *arguments: Any, **keywords: Any) -> Any:
        return self._pdfguard.document._remote("call", self, None, arguments, keywords)

    def __enter__(self) -> Any:
        return self._pdfguard.document._remote("call", self, "__enter__", (), {})

    def __exit__(self, *exception: object) -> Any:
        # An exception and its traceback cannot be copied to the worker: it learns only that the block ended.
        return self._pdfguard.document._remote("call", self, "__exit__", (None, None, None), {})

    def __bool__(self) -> bool:
        return _do(self, "bool")

    def __len__(self) -> int:
        return _do(self, "len")

    def __iter__(self) -> Any:
        return _do(self, "iter")

    def __next__(self) -> Any:
        return _do(self, "next")

    def __getitem__(self, key: Any) -> Any:
        return _do(self, "getitem", key)

    def __setitem__(self, key: Any, value: Any) -> None:
        _do(self, "setitem", key, value)

    def __delitem__(self, key: Any) -> None:
        _do(self, "delitem", key)


def _do(remote: Remote, name: str, *arguments: Any) -> Any:
    return remote._pdfguard.document._remote("do", name, (remote, *arguments))


# By the name of a type in the worker, the names of its methods. Every worker runs the same pypdfium2.
_METHODS: dict[str, frozenset[str]] = {}


class _Request(pickle.Pickler):
    """Pickles a request: a `Remote` goes in as the worker's handle to its object."""

    def __init__(self, file: io.BytesIO, document: "Document") -> None:
        super().__init__(file, protocol=5)
        self.document = document
        self.bound = False  # whether it names an object that only the present worker holds

    def persistent_id(self, obj: object) -> int | None:
        if type(obj) is not Remote:
            return None
        held = obj._pdfguard
        if held.document is not self.document:
            raise ValueError("the object belongs to another document")
        if held.worker is not None:
            if held.worker != self.document._generation:
                raise Lost(LOST)
            self.bound = True
        return held.handle


class _Reply(pickle.Unpickler):
    """Unpickles a reply: a handle comes out as a `Remote` for the object the worker holds under it."""

    def __init__(self, file: io.BytesIO, document: "Document") -> None:
        super().__init__(file)
        self.document = document

    def persistent_load(self, pid: tuple[int, str]) -> Remote:
        return self.document._holds(*pid)


class Guard:
    """pdfguard's own reading of a document, `Document.guard`. `text` and
    `render` take a page's index, and work whatever became of the worker
    before."""

    __slots__ = ("_document",)

    def __init__(self, document: "Document") -> None:
        self._document = document

    def text(self, index: int) -> str:
        """The page's text, in the order PDFium reads it."""
        document = self._document
        index = operator.index(index)
        with document._lock:
            deadline = document._deadline()
            worker = document._worker(deadline)
            return document._read(worker, index, deadline, "text", index, document._limits.max_text_chars)

    def render(
        self,
        index: int,
        *,
        dpi: float | None = None,
        long_edge: int | None = None,
        color: Color = "gray",
        draft: bool = False,
    ) -> Bitmap:
        """The page as a bitmap, at `dpi` pixels per inch or with its longer edge
        `long_edge` pixels; 72 dpi if neither is given. A bitmap that would pass
        `Limits.max_pixels` comes back smaller, in the same shape.

        A `draft` leaves out every object of the page's content that would
        cover less than one pixel each way in this bitmap, and draws the rest as
        usual, annotations and form fields included: a page of countless tiny
        marks can then be drawn within the limits. It leaves the page as it was
        for every later call.

        A render whose worker is stopped or dies (`Timeout`, `MemoryExceeded`,
        `Crashed`) gives what had been drawn by then as the error's `partial`."""
        if dpi is not None and long_edge is not None:
            raise ValueError("give dpi or long_edge, not both")
        if dpi is not None and not dpi > 0:
            raise ValueError("dpi must be positive")
        if long_edge is not None and long_edge < 1:
            raise ValueError("long_edge must be at least 1")
        if color not in CHANNELS:
            raise ValueError(f"color must be one of {sorted(CHANNELS)}")
        document = self._document
        index = operator.index(index)
        with document._lock:
            deadline = document._deadline()
            # One worker for both steps: the page is not opened again between them.
            worker = document._worker(deadline)
            points = document._read(worker, index, deadline, "page_size", index)
            if not all(math.isfinite(edge) and edge > 0 for edge in points):
                raise Damaged(f"the page's size is {points[0]} x {points[1]} points", index)
            scale = (72.0 if dpi is None else dpi) / 72 if long_edge is None else long_edge / max(points)
            width, height = _pixels(points, scale, document._limits.max_pixels)
            size = width * height * CHANNELS[color]
            segment = document._segment(size)
            pixels = segment.buf
            assert pixels is not None  # None only once the segment is closed
            # The segment holds the last bitmap, and the worker may be stopped before it fills it.
            _whiten(pixels, size)
            try:
                document._read(worker, index, deadline, "render", index, width, height, color, segment.name, draft)
            except (Timeout, MemoryExceeded, Crashed) as error:
                # The worker is gone, and what it drew stays.
                drawn = bytes(pixels[:size])
                error.partial = None if drawn.count(WHITE) == size else Bitmap(width, height, color, drawn)
                raise
            return Bitmap(width, height, color, bytes(pixels[:size]))


class Document:
    """An open PDF, read through a worker process of its own.

    `guard` holds pdfguard's own `text` and `render`: they take a page's
    index, and work whatever became of the worker before. `pdf` is the
    document as pypdfium2 has it, for everything else.

    Every call that reaches the worker raises a `PdfError` when the document
    or page cannot be read within the limits; the document stays usable, and
    the next call starts a fresh worker if the last one was lost. Pages are
    numbered from 0. A document may be shared between threads, which take
    turns, but not with a process forked after it was opened: there every
    call raises RuntimeError.
    """

    def __init__(self, path: str | os.PathLike[str], *, password: str | None = None, limits: Limits | None = None):
        self._path = os.path.abspath(os.fspath(path))
        self._password = password
        self._limits = limits or Limits()
        recycle = self._limits.recycle_mib
        self._recycle = (self._limits.memory_mib // 2 if recycle is None else recycle) * MIB
        # Re-entrant: copying a reply here can itself touch an object in the worker.
        self._lock = threading.RLock()
        self._resources = _Resources()
        self._finalizer = weakref.finalize(self, self._resources.close)
        self._generation = 0  # which worker is the present one: it changes whenever a worker is given up
        self._live = 0  # objects of the present worker that the caller still holds
        self._dropped: deque[tuple[int, int]] = deque()  # (worker, handle) of each Remote collected since the last call
        self._released: list[int] = []  # handles the present worker has yet to be told are dropped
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
        # Asked each time: the document can gain and lose pages through `pdf`.
        return len(self.pdf)

    def close(self) -> None:
        """End the worker. Reading a closed document raises ValueError."""
        with self._lock:
            self._resources.close()

    @property
    def worker_pid(self) -> int | None:
        """The process ID of the worker now serving this document, or None between workers."""
        worker = self._resources.worker
        return None if worker is None else worker.process.pid

    @property
    def guard(self) -> Guard:
        """pdfguard's own `text` and `render`, beside pypdfium2's API in `pdf`."""
        return Guard(self)

    @property
    def pdf(self) -> "PdfDocument":
        """The document as pypdfium2 has it, a `pypdfium2.PdfDocument` in the worker.

        Every call on it, and on whatever it gives back, runs in the worker
        within the limits. What can be copied comes back as itself: numbers,
        text, tuples, lists, dicts, images. pypdfium2's own objects stay in the
        worker, and what comes back stands for them here; after the worker is
        replaced they raise `Lost`, and are to be had again from this property,
        which then gives the document as the new worker opened it.
        """
        return cast("PdfDocument", Remote(_Held(self, PDF, None, "pypdfium2._helpers.document.PdfDocument")))

    @property
    def pdfium(self) -> Any:
        """The `pypdfium2` module in the worker, for its raw API and its other classes."""
        return Remote(_Held(self, PDFIUM, None, "builtins.module"))

    def _deadline(self) -> float:
        return time.monotonic() + self._limits.timeout_s

    def _segment(self, size: int) -> SharedMemory:
        """A shared memory segment of at least `size` bytes, kept for the next bitmap."""
        resources = self._resources
        if resources.segment is None or resources.segment.size < size:
            # Let go of the old segment first, so a failure to make the new one leaves none behind.
            old, resources.segment = resources.segment, None
            if old is not None:
                old.close()
                old.unlink()
            resources.segment = SharedMemory(create=True, size=size)
        return resources.segment

    def _reader(self) -> Remote:
        return Remote(_Held(self, READER, None, "pdfguard._worker.Reader"))

    def _read(self, worker: _WorkerProcess, page: int | None, deadline: float, method: str, *arguments: Any) -> Any:
        """What pdfguard's own reader in `worker` gives for the page."""
        buffer = io.BytesIO()
        _Request(buffer, self).dump(("call", self._reader(), method, arguments, {}))
        return self._request(worker, page, deadline, buffer.getvalue())

    def _remote(self, op: str, *arguments: Any) -> Any:
        """What the worker answers to a request on its objects: what a `Remote` asks."""
        with self._lock:
            return self._call(None, self._deadline(), op, *arguments)

    def _methods(self, remote: Remote) -> frozenset[str]:
        kind = remote._pdfguard.kind
        known = _METHODS.get(kind)
        if known is None:
            known = _METHODS[kind] = self._remote("methods", remote)
        return known

    def _holds(self, handle: int, kind: str) -> Remote:
        """A `Remote` for an object the present worker has come to hold for the caller."""
        remote = Remote(_Held(self, handle, self._generation, kind))
        # The finalizer may run at any moment, in any thread: it only leaves a note for the next call.
        weakref.finalize(remote, self._dropped.append, (self._generation, handle))
        self._live += 1
        return remote

    def _call(self, page: int | None, deadline: float, *request: Any) -> Any:
        generation = self._generation
        buffer = io.BytesIO()
        pickler = _Request(buffer, self)
        pickler.dump(request)  # raises Lost for an object of a worker that is gone
        worker = self._worker(deadline)
        if pickler.bound and self._generation != generation:
            raise Lost(LOST)  # the worker had died since the last call
        return self._request(worker, page, deadline, buffer.getvalue())

    def _worker(self, deadline: float) -> _WorkerProcess:
        """A worker with this document open: the one from the last call, or a
        new one if that was lost, has died since, or holds too much to keep."""
        resources = self._resources
        if resources.closed:
            raise ValueError("the document is closed")
        if os.getpid() != resources.pid:
            # Its worker and the pipe to it are the parent's, which would read the replies meant for this process.
            raise RuntimeError("the document was opened in the process this one was forked from: open it again here")
        while self._dropped:
            generation, handle = self._dropped.popleft()
            if generation == self._generation:
                self._live -= 1
                self._released.append(handle)
        worker = resources.worker
        # A worker is not recycled from under objects the caller holds.
        if worker is not None and (
            worker.process.poll() is not None or (worker.footprint > self._recycle and self._live == 0)
        ):
            self._give_up()
            worker = None
        if worker is None:
            worker = resources.worker = _WorkerProcess(self._limits)
            try:
                self._read(worker, None, deadline, "open", self._path, self._password)
            except BaseException:
                # A worker without the document open can answer nothing else.
                self._give_up()
                raise
        return worker

    def _give_up(self) -> None:
        """End the present worker, if it has not ended, and with it every object the caller holds from it."""
        worker = self._resources.worker
        if worker is not None:
            worker.kill()
            self._resources.worker = None
        self._generation += 1
        self._live = 0
        self._released.clear()

    def _request(self, worker: _WorkerProcess, page: int | None, deadline: float, request: bytes) -> Any:
        limits = self._limits
        released, self._released = self._released, []
        try:
            reply = worker.request(pickle.dumps(released) + request, deadline, limits.memory_mib * MIB)
        except BaseException as error:
            self._give_up()  # request() has ended it
            if not isinstance(error, _Stopped):
                raise
            if error.reason == "timeout":
                raise Timeout(f"no answer within {limits.timeout_s:g} s", page) from None
            if error.reason == "memory":
                raise MemoryExceeded(f"the worker held more than {limits.memory_mib} MiB", page) from None
            raise Crashed(f"the worker {error.detail}", page) from None
        status, *rest = _Reply(io.BytesIO(reply), self).load()
        if status == "ok":
            return rest[0]
        if status == "raise":
            raise rest[0]
        kind, detail, more = rest
        if kind == "unreadable":
            raise OSError(more["errno"] or errno.EIO, detail, self._path)
        raise FAILURES[kind](detail, page)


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


def _whiten(pixels: memoryview, size: int) -> None:
    """Make the first `size` bytes of `pixels` white."""
    ctypes.memset((ctypes.c_ubyte * size).from_buffer(pixels), WHITE, size)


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
