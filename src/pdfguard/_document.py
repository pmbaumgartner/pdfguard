"""A document as the caller has it: `Document`, and the `Bitmap`s it draws.

Nothing here imports pypdfium2, so PDFium is never loaded into the calling process.
"""

import ctypes
import math
import operator
import os
import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Self, cast

from pdfguard._errors import Damaged, WorkerLost
from pdfguard._session import Limits, Session
from pdfguard._wire import PDF, PDFIUM

if TYPE_CHECKING:
    import numpy
    from PIL import Image
    from pypdfium2 import PdfDocument

type Color = Literal["gray", "rgb"]

CHANNELS = {"gray": 1, "rgb": 3}
WHITE = 0xFF  # every byte of a white pixel, in either color: there is no alpha
MODES = {"gray": "L", "rgb": "RGB"}  # Pillow's, by color


@dataclass(frozen=True)
class Bitmap:
    """A page drawn on white: `height` rows of `width` pixels, top row first,
    with no padding between rows. A "gray" pixel is one byte; an "rgb" pixel is
    three, red first. `to_pil` and `to_numpy` are pypdfium2's bitmap's, and
    need Pillow and numpy.

    `complete` is False only for what a `Document.render(..., partial=True)` had drawn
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


class Document:
    """An open PDF, read through a worker process of its own.

    `path` is the file to read, or the document itself as `bytes`, which
    every worker is given a copy of.

    `text` and `render` are pdfguard's own: they take a page's index, and
    work whatever became of the worker before. `pdf` is the document as
    pypdfium2 has it, for everything else; its calls run under the same
    limits, but what they give back is lost with the worker.

    `workers` is how many worker processes may read the document at once: that
    many threads can call `text` and `render` side by side. The others start
    when they are first needed, each opens the document itself, and each has
    the limits to itself. `pdf` is the first worker's alone, and the others
    read the document without what was changed through it; with one thread
    reading at a time, every call goes to the first.

    Every call that reaches the worker raises a `PdfError` when the document
    or page cannot be read within the limits; the document stays usable, and
    the next call starts a fresh worker if the last one was lost. Pages are
    numbered from 0, and a negative index counts from the end. A document may
    be shared between threads, which take turns, but not with a process forked
    after it was opened: there every call raises RuntimeError.
    """

    def __init__(
        self,
        path: str | os.PathLike[str] | bytes,
        *,
        password: str | None = None,
        limits: Limits | None = None,
        workers: int = 1,
    ):
        workers = operator.index(workers)
        if workers < 1:
            raise ValueError("workers must be at least 1")
        source = path if isinstance(path, bytes) else os.path.abspath(os.fspath(path))
        if isinstance(source, str):
            # A file that cannot be read at all fails here, without a worker started for it.
            with open(source, "rb"):
                pass
        self._workers = workers
        self._first = Session(source, password, limits or Limits())  # `pdf`'s
        # A worker each, the first first: the others are made when `text` or `render` first needs them.
        self._sessions = [self._first]
        self._busy: set[Session] = set()  # those a thread is reading through
        self._turn = threading.Condition()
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
        # Asked each time, of the first worker, and so can raise as any call can: the document can gain and lose
        # pages through `pdf`.
        return len(self.pdf)

    def close(self) -> None:
        """End the document's workers. Reading a closed document raises ValueError."""
        self._first.close()
        with self._turn:
            sessions = list(self._sessions)  # all of them: none is made once the first is closed
            self._turn.notify_all()  # every thread waiting for a session, to find the document closed
        for session in sessions[1:]:  # the first is closed above
            session.close()

    def text(self, index: int) -> str:
        """The page's text, in the order PDFium reads it."""
        index = operator.index(index)
        with self._free_session() as session, session.reading(index) as read:
            return read("text", index, session.limits.max_text_chars)

    def render(
        self,
        index: int,
        *,
        dpi: float | None = None,
        long_edge: int | None = None,
        color: Color = "gray",
        partial: bool = False,
    ) -> Bitmap:
        """The page as a bitmap, at `dpi` pixels per inch or with its longer edge
        `long_edge` pixels; 72 dpi if neither is given. Gray unless `color` is
        "rgb". A bitmap that would pass `Limits.max_pixels` comes back smaller,
        in the same shape.

        With `partial`, a render whose worker is lost (`WorkerLost`) once
        something is drawn gives what had been drawn by then, on white, as a
        bitmap whose `complete` is False, instead of raising."""
        if dpi is not None and long_edge is not None:
            raise ValueError("give dpi or long_edge, not both")
        if dpi is not None and not dpi > 0:
            raise ValueError("dpi must be positive")
        if long_edge is not None and long_edge < 1:
            raise ValueError("long_edge must be at least 1")
        if color not in CHANNELS:
            raise ValueError(f"color must be one of {sorted(CHANNELS)}")
        index = operator.index(index)
        # One worker for both steps: the page is not opened again between them.
        with self._free_session() as session, session.reading(index) as read:
            points = read("page_size", index)
            if not all(math.isfinite(edge) and edge > 0 for edge in points):
                raise Damaged(f"the page's size is {points[0]} x {points[1]} points", index)
            scale = (72.0 if dpi is None else dpi) / 72 if long_edge is None else long_edge / max(points)
            width, height = _pixels(points, scale, session.limits.max_pixels)
            size = width * height * CHANNELS[color]
            segment = session.segment(size)
            pixels = segment.buf
            assert pixels is not None  # None only once the segment is closed
            # The segment holds the last bitmap, and the worker may be stopped before it fills it.
            _whiten(pixels, size)
            try:
                read("render", index, width, height, color, segment.name)
            except WorkerLost:
                if not partial:
                    raise
                # The worker is gone, and what it drew stays.
                drawn = bytes(pixels[:size])
                if drawn.count(WHITE) == size:
                    raise
                return Bitmap(width, height, color, drawn, complete=False)
            return Bitmap(width, height, color, bytes(pixels[:size]))

    @property
    def worker_pids(self) -> tuple[int, ...]:
        """The process IDs of the workers serving this document now, the first worker's first if it has one;
        a worker that was lost has none until the next call that needs it."""
        with self._turn:
            sessions = list(self._sessions)
        return tuple(pid for session in sessions if (pid := session.worker_pid) is not None)

    @property
    def pdf(self) -> "PdfDocument":
        """The document as pypdfium2 has it, a `pypdfium2.PdfDocument` in the worker.

        Every call on it, and on whatever it gives back, runs in the worker
        within the limits. What can be copied comes back as itself: numbers,
        text, tuples, lists, dicts, images. pypdfium2's own objects stay in the
        worker, and what comes back stands for them here, as a `Remote`; after
        the worker is replaced they raise `Stale`, and are to be had again from
        this property, which then gives the document as the new worker opened it.
        """
        # Typed as what it stands for, so that pypdfium2's names and signatures are checked and completed. It is a
        # `Remote`, as is every pypdfium2 object it gives; `pdfium` is a module, which no annotation can name.
        return cast("PdfDocument", self._first.shared(PDF, "pypdfium2._helpers.document.PdfDocument"))

    @property
    def pdfium(self) -> Any:
        """The `pypdfium2` module in the worker, for its raw API and its other classes, as a `Remote`."""
        return self._first.shared(PDFIUM, "builtins.module")

    @contextmanager
    def _free_session(self) -> Generator[Session]:
        """A session to read a page through, which no other thread reads through meanwhile: the first that is
        free, so that a caller with one thread sees what it changed through `pdf`, or a new one, of which there
        come to be as many as are needed at once, up to `workers`."""
        with self._turn:
            while True:
                self._first.check()  # each time round: the document may have been closed while this thread waited
                session = next((session for session in self._sessions if session not in self._busy), None)
                if session is None and len(self._sessions) < self._workers:
                    # It starts its worker in the call that first reads through it, within that call's time limit.
                    session = Session(self._first.source, self._first.password, self._first.limits)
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
