"""A document as the caller has it: `Document`, and the `Bitmap`s it draws.

Nothing here imports pypdfium2, so PDFium is never loaded into the calling process.
"""

import ctypes
import math
import operator
import os
import sys
import threading
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from multiprocessing.shared_memory import SharedMemory
from typing import TYPE_CHECKING, Any, Literal, Self, cast

from pdfguard._errors import Damaged, WorkerLost
from pdfguard._slot import Limits, Slot, claim
from pdfguard._wire import BYTES_PER_PIXEL, PDF, PDFIUM

if TYPE_CHECKING:
    import numpy
    from PIL import Image
    from pypdfium2 import PdfDocument

type Color = Literal["gray", "rgb"]

_WHITE = 0xFF  # every byte of a white pixel, in either color: there is no alpha
_PIL_MODES = {"gray": "L", "rgb": "RGB"}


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

        return Image.frombytes(_PIL_MODES[self.color], (self.width, self.height), self.data)

    def to_numpy(self) -> "numpy.ndarray":
        """The bitmap as a numpy array of `height` rows of `width` pixels, each of
        three values for "rgb". The array reads `data` in place, and so is read-only."""
        import numpy

        channels = BYTES_PER_PIXEL[self.color]
        shape = (self.height, self.width) if channels == 1 else (self.height, self.width, channels)
        return numpy.frombuffer(self.data, numpy.uint8).reshape(shape)


class Document:
    """An open PDF, read through a worker process of its own.

    `source` is a file's path, or the document itself as `bytes`, which
    every worker is given a copy of.

    `text` and `render` are pdfguard's own: they take a page's index, and
    work whatever became of the worker before. `pdf` is the document as
    pypdfium2 has it, for everything else; its calls run under the same
    limits, but what they give back is lost with the worker.

    `workers` is how many worker processes may read the document at once: that
    many threads can call `text` and `render` side by side. The others start
    when they are first needed, each opens the document itself, and each has
    the limits to itself. `pdf` is the first worker's alone (or, once that
    one is lost, its replacement's), and the others read the document
    without what was changed through it; with one thread reading at a time,
    every call goes to the first.

    Every call that reaches the worker raises a `PdfError` when the document
    or page cannot be read within the limits; the document stays usable, and
    the next call starts a fresh worker if the last one was lost. Pages are
    numbered from 0, and a negative index counts from the end. A document may
    be shared between threads, which take turns, but not with a process forked
    after it was opened: there every call raises RuntimeError.
    """

    def __init__(
        self,
        source: str | os.PathLike[str] | bytes,
        *,
        password: str | None = None,
        limits: Limits | None = None,
        workers: int = 1,
    ):
        workers = operator.index(workers)
        if workers < 1:
            raise ValueError("workers must be at least 1")
        source = source if isinstance(source, bytes) else os.path.abspath(os.fspath(source))
        if isinstance(source, str):
            # A file that cannot be read at all fails here, without a worker started for it.
            with open(source, "rb"):
                pass
        self._workers = workers
        self._claims = threading.Condition()
        self._first = Slot(source, password, limits or Limits(), self._claims)  # `pdf`'s
        # A slot for each worker, the first first: the others are made when `text` or `render` first needs them.
        self._slots = [self._first]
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
        with self._claims:
            slots = list(self._slots)  # all of them: none is made once the first is closed
            # Every slot at once, before any call ends: a thread that has a slot and has yet to read through it
            # finds it closed, as does every thread waiting for one, notified here.
            for slot in slots:
                slot.mark_closed()
            self._claims.notify_all()
        for slot in slots:
            slot.close()

    def text(self, index: int) -> str:
        """The page's text, in the order PDFium reads it."""
        index = operator.index(index)
        with self._claim_slot() as slot, slot.reading(index) as read:
            return read("text", index, slot.limits.max_text_chars)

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
        _check_render_args(dpi, long_edge, color)
        index = operator.index(index)
        # One worker and one deadline for both requests: no other call can change the page between them.
        with self._claim_slot() as slot, slot.reading(index) as read:
            size_pt = read("page_size", index)
            if not all(math.isfinite(edge) and edge > 0 for edge in size_pt):
                raise Damaged(f"the page's size is {size_pt[0]} x {size_pt[1]} points", index)
            width, height = _bitmap_size(size_pt, _scale(size_pt, dpi, long_edge), slot.limits.max_pixels)
            size = width * height * BYTES_PER_PIXEL[color]
            with _white_segment(size) as (name, pixels):
                try:
                    read("render", index, width, height, color, name)
                except WorkerLost:
                    if not partial:
                        raise
                    # The worker is gone, and what it drew stays.
                    drawn = bytes(pixels[:size])
                    if drawn.count(_WHITE) == size:
                        raise
                    return Bitmap(width, height, color, drawn, complete=False)
                return Bitmap(width, height, color, bytes(pixels[:size]))

    @property
    def worker_pids(self) -> tuple[int, ...]:
        """The process IDs of the workers serving this document now, the first worker's first if it has one;
        a worker that was lost has none until the next call that needs it."""
        with self._claims:
            slots = list(self._slots)
        return tuple(pid for slot in slots if (pid := slot.worker_pid) is not None)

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
        return cast("PdfDocument", self._first.fixed_remote(PDF, "pypdfium2._helpers.document.PdfDocument"))

    @property
    def pdfium(self) -> Any:
        """The `pypdfium2` module in the worker, for its raw API and its other classes, as a `Remote`."""
        return self._first.fixed_remote(PDFIUM, "builtins.module")

    def _claim_slot(self) -> AbstractContextManager[Slot]:
        """A slot to read a page through, claimed for this call alone: the first that no call has claimed, so that a
        caller with one thread sees what it changed through `pdf`, or a new one, of which there come to be as
        many as are needed at once, up to `workers`; or, when there can be no other, the first to be let go."""
        return claim(self._claims, self._free_slot)

    def _free_slot(self) -> Slot | None:
        """The first slot no call has claimed, or a new one if there can be another; None if neither. Under `_claims`,
        and asked again each time a slot is let go: the document may have been closed while this thread waited."""
        self._first.check_usable()
        slot = next((slot for slot in self._slots if not slot.claimed), None)
        if slot is None and len(self._slots) < self._workers:
            # It starts its worker in the call that first reads through it, within that call's time limit.
            slot = Slot(self._first.source, self._first.password, self._first.limits, self._claims)
            self._slots.append(slot)
        return slot


def _check_render_args(dpi: float | None, long_edge: int | None, color: str) -> None:
    if dpi is not None and long_edge is not None:
        raise ValueError("give dpi or long_edge, not both")
    if dpi is not None and not dpi > 0:
        raise ValueError("dpi must be positive")
    if long_edge is not None and operator.index(long_edge) < 1:
        raise ValueError("long_edge must be at least 1")
    if color not in BYTES_PER_PIXEL:
        raise ValueError(f"color must be one of {sorted(BYTES_PER_PIXEL)}")


def _scale(size_pt: tuple[float, float], dpi: float | None, long_edge: int | None) -> float:
    """Pixels per point: `long_edge` pixels on the page's longer edge if it is given, or else `dpi`, 72 unless given."""
    if long_edge is not None:
        return long_edge / max(size_pt)
    return (72.0 if dpi is None else dpi) / 72


@contextmanager
def _white_segment(size: int) -> Generator[tuple[str, memoryview]]:
    """A new shared memory segment's name and its first `size` bytes, all white, for the worker to draw on: it may be
    stopped before it draws anything. The segment is removed on leaving.

    A segment for one bitmap alone: one kept for the next would hold its room in /dev/shm for as long as the
    document is open."""
    segment = SharedMemory(create=True, size=size)
    try:
        if sys.platform == "linux":
            # tmpfs finds a page room when it is first written, and a write that finds none in /dev/shm is a SIGBUS, in
            # whichever process made it: take the room for every page now, or raise OSError.
            # `_fd`, the segment's descriptor, is CPython's own, and has no type in typeshed.
            os.posix_fallocate(cast("Any", segment)._fd, 0, size)
        pixels = segment.buf
        assert pixels is not None  # None only once the segment is closed
        ctypes.memset((ctypes.c_ubyte * size).from_buffer(pixels), _WHITE, size)
        yield segment.name, pixels
    finally:
        segment.close()
        segment.unlink()


def _bitmap_size(size_pt: tuple[float, float], scale: float, max_pixels: int) -> tuple[int, int]:
    """The bitmap size for a page of `size_pt` at `scale` pixels per point, shrunk to fit `max_pixels`."""
    width_pt, height_pt = size_pt
    scale = min(scale, math.sqrt(max_pixels / (width_pt * height_pt)))
    width, height = max(1, round(width_pt * scale)), max(1, round(height_pt * scale))
    # Rounding, or an edge held at one pixel, can still leave the product over.
    if width * height > max_pixels:
        if width >= height:
            width = max(1, max_pixels // height)
        else:
            height = max(1, max_pixels // width)
    return width, height
