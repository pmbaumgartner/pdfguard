"""The calling process's side of a document: its limits and errors, the reading of it through one worker
after another, and the stand-ins for the objects in those workers.

Nothing here imports pypdfium2, so PDFium is never loaded into the calling process.
"""

import ctypes
import errno
import io
import math
import operator
import os
import pickle
import threading
import time
import weakref
from collections import deque
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from multiprocessing.shared_memory import SharedMemory
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Self, cast

from pdfguard._process import Stopped, WorkerProcess, started
from pdfguard._wire import PDF, PDFIUM, READER

if TYPE_CHECKING:
    import numpy
    from PIL import Image
    from pypdfium2 import PdfDocument

type Color = Literal["gray", "rgb"]

MIB = 2**20
CHANNELS = {"gray": 1, "rgb": 3}
WHITE = 0xFF  # every byte of a white pixel, in either color: there is no alpha
MODES = {"gray": "L", "rgb": "RGB"}  # Pillow's, by color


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
    pypdfium2's own API."""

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
    need Pillow and numpy.

    `complete` is False only for what a `render(..., partial=True)` had drawn
    when its worker was stopped or died."""

    width: int
    height: int
    color: Color
    data: bytes = field(repr=False)
    complete: bool = True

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


class _Resources:
    """What a session holds outside this process's own memory, so it can be
    released when the session is collected without having been closed."""

    def __init__(self) -> None:
        self.worker: WorkerProcess | None = None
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

    session: "_Session"
    handle: int  # the worker's name for the object
    worker: int | None  # which of the session's workers holds it; None for one that every worker holds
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
        session = self._pdfguard.session
        if name in session.methods(self):
            return lambda *arguments, **keywords: session.ask("call", self, name, arguments, keywords)
        return session.ask("get", self, name)

    def __setattr__(self, name: str, value: Any) -> None:
        self._pdfguard.session.ask("set", self, name, value)

    def __call__(self, *arguments: Any, **keywords: Any) -> Any:
        return self._pdfguard.session.ask("call", self, None, arguments, keywords)

    def __enter__(self) -> Any:
        return self._pdfguard.session.ask("call", self, "__enter__", (), {})

    def __exit__(self, *exception: object) -> Any:
        # An exception and its traceback cannot be copied to the worker: it learns only that the block ended.
        return self._pdfguard.session.ask("call", self, "__exit__", (None, None, None), {})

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
    return remote._pdfguard.session.ask("do", name, (remote, *arguments))


# By the name of a type in the worker, the names of its methods. Every worker runs the same pypdfium2.
_METHODS: dict[str, frozenset[str]] = {}


class _Request(pickle.Pickler):
    """Pickles a request: a `Remote` goes in as the worker's handle to its object."""

    def __init__(self, file: io.BytesIO, session: "_Session") -> None:
        super().__init__(file, protocol=5)
        self.session = session
        self.bound = False  # whether it names an object that only the present worker holds

    def persistent_id(self, obj: object) -> int | None:
        if type(obj) is not Remote:
            return None
        held = obj._pdfguard
        if held.session is not self.session:
            raise ValueError("the object belongs to another document")
        if held.worker is not None:
            if held.worker != self.session.generation:
                raise Lost(LOST)
            self.bound = True
        return held.handle


class _Reply(pickle.Unpickler):
    """Unpickles a reply: a handle comes out as a `Remote` for the object the worker holds under it."""

    def __init__(self, file: io.BytesIO, session: "_Session") -> None:
        super().__init__(file)
        self.session = session

    def persistent_load(self, pid: tuple[int, str]) -> Remote:
        return self.session.holds(*pid)


class Guard:
    """pdfguard's own reading of a document, `Document.guard`. `text` and
    `render` take a page's index, and work whatever became of the worker
    before."""

    __slots__ = ("_document",)

    def __init__(self, document: "Document") -> None:
        self._document = document

    def text(self, index: int) -> str:
        """The page's text, in the order PDFium reads it."""
        index = operator.index(index)
        with self._document._reading() as session:
            return session.text(index)

    def render(
        self,
        index: int,
        *,
        dpi: float | None = None,
        long_edge: int | None = None,
        color: Color = "gray",
        draft: bool = False,
        partial: bool = False,
    ) -> Bitmap:
        """The page as a bitmap, at `dpi` pixels per inch or with its longer edge
        `long_edge` pixels; 72 dpi if neither is given. A bitmap that would pass
        `Limits.max_pixels` comes back smaller, in the same shape.

        A `draft` leaves out every object of the page's content that would
        cover less than one pixel each way in this bitmap, and draws the rest as
        usual, annotations and form fields included: a page of countless tiny
        marks can then be drawn within the limits. It leaves the page as it was
        for every later call.

        With `partial`, a render whose worker is stopped or dies (`Timeout`,
        `MemoryExceeded`, `Crashed`) once something is drawn gives what had been
        drawn by then, on white, as a bitmap whose `complete` is False, instead of
        raising."""
        if dpi is not None and long_edge is not None:
            raise ValueError("give dpi or long_edge, not both")
        if dpi is not None and not dpi > 0:
            raise ValueError("dpi must be positive")
        if long_edge is not None and long_edge < 1:
            raise ValueError("long_edge must be at least 1")
        if color not in CHANNELS:
            raise ValueError(f"color must be one of {sorted(CHANNELS)}")
        index = operator.index(index)
        with self._document._reading() as session:
            return session.render(index, dpi, long_edge, color, draft, partial)


class _Session:
    """A document read through one worker at a time, which is replaced when it is lost: the worker, the objects
    the caller holds from it, and the calls on it, which take turns. A `Document` has one for each of its
    workers."""

    def __init__(self, path: str, password: str | None, limits: Limits) -> None:
        self.path = path
        self.password = password
        self.limits = limits
        recycle = limits.recycle_mib
        self._recycle = (limits.memory_mib // 2 if recycle is None else recycle) * MIB
        self._result_limit = limits.max_result_mib * MIB
        # The most bytes a worker sends, unless it is broken. A page's text is bounded by its own limit, at most
        # 4 bytes a character, not by the result limit.
        self._reply_limit = max(self._result_limit, 4 * limits.max_text_chars) + MIB
        # Re-entrant: copying a reply here can itself touch an object in the worker.
        self._lock = threading.RLock()
        self._resources = _Resources()
        self._finalizer = weakref.finalize(self, self._resources.close)
        self.generation = 0  # which worker is the present one: it changes whenever a worker is given up
        self._live = 0  # objects of the present worker that the caller still holds
        self._dropped: deque[tuple[int, int]] = deque()  # (worker, handle) of each Remote collected since the last call
        self._released: list[int] = []  # handles the present worker has yet to be told are dropped

    def open(self) -> None:
        """Start the worker and have it open the document now, where the first call would otherwise."""
        with self._lock:
            self._worker(self._deadline())

    def close(self) -> None:
        """End the worker, once a call another thread is making on it has ended. Every call from now on raises
        ValueError, and so does one still waiting for its turn."""
        self._resources.closed = True  # at once: a call still waiting for the lock finds it closed
        with self._lock:
            self._resources.close()

    def check(self) -> None:
        """Raise unless the session can be read through: ValueError once it is closed, RuntimeError in a process
        forked after it was opened."""
        resources = self._resources
        if resources.closed:
            raise ValueError("the document is closed")
        if os.getpid() != resources.pid:
            # Its worker and the pipe to it are the parent's, which would read the replies meant for this process.
            raise RuntimeError("the document was opened in the process this one was forked from: open it again here")

    @property
    def worker_pid(self) -> int | None:
        """The process ID of the present worker, or None between workers."""
        worker = self._resources.worker
        return None if worker is None else worker.process.pid

    def text(self, index: int) -> str:
        with self._lock:
            deadline = self._deadline()
            worker = self._worker(deadline)
            return self._read(worker, index, deadline, "text", index, self.limits.max_text_chars)

    def render(
        self, index: int, dpi: float | None, long_edge: int | None, color: Color, draft: bool, partial: bool
    ) -> Bitmap:
        with self._lock:
            deadline = self._deadline()
            # One worker for both steps: the page is not opened again between them.
            worker = self._worker(deadline)
            points = self._read(worker, index, deadline, "page_size", index)
            if not all(math.isfinite(edge) and edge > 0 for edge in points):
                raise Damaged(f"the page's size is {points[0]} x {points[1]} points", index)
            scale = (72.0 if dpi is None else dpi) / 72 if long_edge is None else long_edge / max(points)
            width, height = _pixels(points, scale, self.limits.max_pixels)
            size = width * height * CHANNELS[color]
            segment = self._segment(size)
            pixels = segment.buf
            assert pixels is not None  # None only once the segment is closed
            # The segment holds the last bitmap, and the worker may be stopped before it fills it.
            _whiten(pixels, size)
            try:
                self._read(worker, index, deadline, "render", index, width, height, color, segment.name, draft)
            except (Timeout, MemoryExceeded, Crashed):
                if not partial:
                    raise
                # The worker is gone, and what it drew stays.
                drawn = bytes(pixels[:size])
                if drawn.count(WHITE) == size:
                    raise
                return Bitmap(width, height, color, drawn, complete=False)
            return Bitmap(width, height, color, bytes(pixels[:size]))

    def ask(self, op: str, *arguments: Any) -> Any:
        """What the worker answers to a request on its objects: what a `Remote` asks."""
        with self._lock:
            deadline = self._deadline()
            generation = self.generation
            buffer = io.BytesIO()
            pickler = _Request(buffer, self)
            pickler.dump((op, *arguments))  # raises Lost for an object of a worker that is gone
            worker = self._worker(deadline)
            if pickler.bound and self.generation != generation:
                raise Lost(LOST)  # the worker had died since the last call
            return self._request(worker, None, deadline, buffer.getvalue())

    def methods(self, remote: Remote) -> frozenset[str]:
        kind = remote._pdfguard.kind
        known = _METHODS.get(kind)
        if known is None:
            known = _METHODS[kind] = self.ask("methods", remote)
        return known

    def holds(self, handle: int, kind: str) -> Remote:
        """A `Remote` for an object the present worker has come to hold for the caller."""
        remote = Remote(_Held(self, handle, self.generation, kind))
        # The finalizer may run at any moment, in any thread: it only leaves a note for the next call.
        weakref.finalize(remote, self._dropped.append, (self.generation, handle))
        self._live += 1
        return remote

    def _deadline(self) -> float:
        return time.monotonic() + self.limits.timeout_s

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

    def _read(self, worker: WorkerProcess, page: int | None, deadline: float, method: str, *arguments: Any) -> Any:
        """What pdfguard's own reader in `worker` gives for the page."""
        buffer = io.BytesIO()
        _Request(buffer, self).dump(("call", self._reader(), method, arguments, {}))
        return self._request(worker, page, deadline, buffer.getvalue())

    def _worker(self, deadline: float) -> WorkerProcess:
        """A worker with this document open: the one from the last call, or a
        new one if that was lost, has died since, or holds too much to keep."""
        self.check()
        resources = self._resources
        while self._dropped:
            generation, handle = self._dropped.popleft()
            if generation == self.generation:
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
            worker = resources.worker = started()
            try:
                self._read(worker, None, deadline, "open", self.path, self.password, self._result_limit)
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
        self.generation += 1
        self._live = 0
        self._released.clear()

    def _request(self, worker: WorkerProcess, page: int | None, deadline: float, request: bytes) -> Any:
        limits = self.limits
        released, self._released = self._released, []
        try:
            message = pickle.dumps(released) + request
            reply = worker.request(message, deadline, limits.memory_mib * MIB, self._reply_limit)
        except BaseException as error:
            self._give_up()  # request() has ended it
            if not isinstance(error, Stopped):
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
            raise OSError(more["errno"] or errno.EIO, detail, self.path)
        raise FAILURES[kind](detail, page)


class Document:
    """An open PDF, read through a worker process of its own.

    `guard` holds pdfguard's own `text` and `render`: they take a page's
    index, and work whatever became of the worker before. `pdf` is the
    document as pypdfium2 has it, for everything else.

    `workers` is how many worker processes may read the document at once: that
    many threads can call `guard` side by side. The others start when they are
    first needed, each opens the file itself, and each has the limits to
    itself. `pdf` is the first worker's alone, and the others read the file
    without what was changed through it; with one thread reading at a time,
    every call goes to the first.

    Every call that reaches the worker raises a `PdfError` when the document
    or page cannot be read within the limits; the document stays usable, and
    the next call starts a fresh worker if the last one was lost. Pages are
    numbered from 0. A document may be shared between threads, which take
    turns, but not with a process forked after it was opened: there every
    call raises RuntimeError.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        password: str | None = None,
        limits: Limits | None = None,
        workers: int = 1,
    ):
        workers = operator.index(workers)
        if workers < 1:
            raise ValueError("workers must be at least 1")
        self._workers = workers
        self._first = _Session(os.path.abspath(os.fspath(path)), password, limits or Limits())  # `pdf`'s
        # A worker each, the first first: the others are made when `guard` first needs them.
        self._sessions = [self._first]
        self._busy: set[_Session] = set()  # those a thread is reading through
        self._turn = threading.Condition()
        # A file that cannot be read at all is the caller's error, not the document's.
        with open(self._first.path, "rb"):
            pass
        try:
            self._first.open()
        except BaseException:
            self._first.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exception: object) -> None:
        self.close()

    def __len__(self) -> int:
        # Asked each time: the document can gain and lose pages through `pdf`.
        return len(self.pdf)

    def close(self) -> None:
        """End the document's workers. Reading a closed document raises ValueError."""
        self._first.close()
        with self._turn:
            sessions = list(self._sessions)  # all of them: none is made once the first is closed
            self._turn.notify_all()  # every thread waiting for a session, to find the document closed
        for session in sessions[1:]:  # the first is closed above
            session.close()

    @property
    def worker_pid(self) -> int | None:
        """The process ID of the worker now serving this document, the first if it has several, or None
        between workers."""
        return self._first.worker_pid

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
        return cast("PdfDocument", Remote(_Held(self._first, PDF, None, "pypdfium2._helpers.document.PdfDocument")))

    @property
    def pdfium(self) -> Any:
        """The `pypdfium2` module in the worker, for its raw API and its other classes."""
        return Remote(_Held(self._first, PDFIUM, None, "builtins.module"))

    @contextmanager
    def _reading(self) -> Generator[_Session]:
        """A session to read a page through, which no other thread reads through meanwhile: the first that is
        free, so that a caller with one thread sees what it changed through `pdf`, or a new one, of which there
        come to be as many as are needed at once, up to `workers`."""
        with self._turn:
            while True:
                self._first.check()  # each time round: the document may have been closed while this thread waited
                session = next((session for session in self._sessions if session not in self._busy), None)
                if session is None and len(self._sessions) < self._workers:
                    # It starts its worker in the call that first reads through it, within that call's time limit.
                    session = _Session(self._first.path, self._first.password, self._first.limits)
                    self._sessions.append(session)
                if session is not None:
                    break
                self._turn.wait()
            self._busy.add(session)
        try:
            yield session
        finally:
            with self._turn:
                self._busy.remove(session)
                self._turn.notify()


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
