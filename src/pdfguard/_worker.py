"""The worker process: the only place PDFium runs.

The calling process starts it as `python -m pdfguard._worker CHANNEL`, perhaps
before it has a document for it. CHANNEL is an inherited file descriptor, or on
Windows a handle, and carries one request at a time and its reply, both
pickled. The standard input is a pipe that carries nothing, and whose end says
the calling process is gone.

A request acts on an object kept here: it reads or sets an attribute of it,
calls it, or calls one of its methods. What comes of that is copied into the
reply if it can be, as numbers, text, containers and images can. Anything else,
and every object of pypdfium2's or of ctypes', stays here, and the reply
carries a handle to it for later requests to name. Three objects are kept under
fixed handles: pdfguard's `_Reader`, the pypdfium2 module and, once the
reader has opened it, the document.

An exception a request raises is raised again in the calling process. One that
is not an `Exception` ends this process, which the calling process reports as
a crash.
"""

import ctypes
import errno
import io
import itertools
import logging
import operator
import os
import pickle
import signal
import sys
import threading
import traceback
import types
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import closing, contextmanager, suppress
from multiprocessing.shared_memory import SharedMemory
from typing import Any, override

import pypdfium2 as pdfium
import pypdfium2.raw as raw

from pdfguard._errors import Damaged, Encrypted, PdfError, ResultTooLarge, TextTooLong
from pdfguard._wire import BYTES_PER_PIXEL, CHUNK, FIRST, PDF, PDFIUM, READER, Channel

# Annotations are drawn, as viewers show them. The limited image cache drops
# decoded images while the page is drawn instead of keeping them all until it
# closes: a page of 400 images peaked at 304 MiB with it and 698 MiB without.
_RENDER_FLAGS = raw.FPDF_ANNOT | raw.FPDF_RENDER_LIMITEDIMAGECACHE
# By color: the bitmap format, and the flags that give it. A gray bitmap is drawn in gray without FPDF_GRAYSCALE. That
# flag would have PDFium copy each image whole, decoded at full size, to make it gray before drawing it, where without
# it each row is made gray as it is drawn, to within one level of the same pixels.
_FORMATS = {
    "gray": (raw.FPDFBitmap_Gray, 0),
    "rgb": (raw.FPDFBitmap_BGR, raw.FPDF_REVERSE_BYTE_ORDER),
}
_PDFIUM_PACKAGES = {"pypdfium2", "pypdfium2_raw"}
# Packages whose objects are never copied to the calling process: pypdfium2's
# would load PDFium there to be unpickled, and ctypes' are addresses in this
# process's memory.
_STAYING_PACKAGES = _PDFIUM_PACKAGES | {"ctypes", "_ctypes"}
_NOTHING = object()


@contextmanager
def _shared_pixels(segment_name: str, size: int) -> Generator[int]:
    """The address of the first `size` bytes of the calling process's shared memory segment."""
    # Untracked: the segment belongs to the calling process, which removes it.
    memory = SharedMemory(name=segment_name, track=False)
    try:
        assert memory.buf is not None  # None only once the segment is closed
        pixels = (ctypes.c_ubyte * size).from_buffer(memory.buf)
        try:
            yield ctypes.addressof(pixels)
        finally:
            # The segment cannot close while the array still borrows its buffer.
            del pixels
    finally:
        memory.close()


class _Reader:
    """pdfguard's own reading of the document: what `Document.render` and `Document.text` ask for."""

    def __init__(self, objects: dict[int, Any]) -> None:
        self._objects = objects

    def open(self, source: str | ctypes.Array[ctypes.c_char], password: str | None) -> None:
        """Open the document, a file's path or the document itself, to be kept under the handle PDF. PDFium reads
        the document in place, from the memory it was received into."""
        if isinstance(source, str):
            # pypdfium2's own error for a file it cannot find has no errno, where this one is the usual.
            with open(source, "rb"):
                pass
        try:
            document = pdfium.PdfDocument(source, password=password)
        except pdfium.PdfiumError as error:
            if error.err_code == raw.FPDF_ERR_FILE:
                raise OSError(errno.EIO, str(error), source if isinstance(source, str) else None) from None
            if error.err_code in (raw.FPDF_ERR_PASSWORD, raw.FPDF_ERR_SECURITY):
                raise Encrypted(str(error)) from None
            raise  # Damaged, as every PdfiumError a request raises
        # Form fields are drawn through a form environment, which has to exist before any page is counted or loaded.
        document.init_forms()
        self._objects[PDF] = document

    @property
    def _document(self) -> pdfium.PdfDocument:
        document = self._objects[PDF]
        if document.raw is None:
            raise ValueError("the document was closed in the worker, through Document.pdf")
        return document

    def _resolve_index(self, index: int) -> tuple[pdfium.PdfDocument, int]:
        """The document, and the index of one of its pages as it has them now: `index`, or counted from the end
        if it is negative."""
        document = self._document
        pages = len(document)
        if not -pages <= index < pages:
            raise IndexError(f"page index {index} is out of range: the document has {pages} pages")
        return document, index % pages

    def page_size(self, index: int) -> tuple[float, float]:
        document, index = self._resolve_index(index)
        # Read from the page's dictionary: its content is not parsed.
        return document.get_page_size(index)

    def render(self, index: int, width: int, height: int, color: str, segment_name: str) -> None:
        """Draw the page into the calling process's shared memory segment, `height` packed rows of `width` pixels,
        over the white the calling process has filled them with."""
        bitmap_format, color_flags = _FORMATS[color]
        channels = BYTES_PER_PIXEL[color]
        document, index = self._resolve_index(index)
        with closing(document[index]) as page, _shared_pixels(segment_name, width * height * channels) as address:
            # Rows are packed: the stride is the row's own length, without PDFium's padding to 4 bytes.
            bitmap = raw.FPDFBitmap_CreateEx(width, height, bitmap_format, address, width * channels)
            if not bitmap:
                raise Damaged(f"PDFium made no {width}x{height} bitmap")
            try:
                flags = _RENDER_FLAGS | color_flags
                raw.FPDF_RenderPageBitmap(bitmap, page, 0, 0, width, height, 0, flags)
                # FPDF_ANNOT leaves form fields out: the form environment draws them, over the page.
                if page.formenv:
                    raw.FPDF_FFLDraw(page.formenv, bitmap, page, 0, 0, width, height, 0, flags)
            finally:
                raw.FPDFBitmap_Destroy(bitmap)

    def text(self, index: int, max_chars: int) -> str:
        document, index = self._resolve_index(index)
        with closing(document[index]) as page, closing(page.get_textpage()) as textpage:
            count = textpage.count_chars()
            if count > max_chars:
                raise TextTooLong(f"the page has {count} characters, over the limit of {max_chars}")
            return textpage.get_text_range() if count > 0 else ""


def _package(obj: object) -> str | None:
    """The top-level package of the module that defines `obj`, if it is a class or a function, or else its type."""
    named = isinstance(obj, (type, types.FunctionType, types.BuiltinFunctionType))
    module = (obj if named else type(obj)).__module__
    return module.partition(".")[0] if isinstance(module, str) else None


def _stays(obj: object) -> bool:
    """Whether `obj` stays here, with a handle going to the calling process, instead of being copied there."""
    if isinstance(obj, (types.ModuleType, types.GeneratorType, types.MethodType)):
        return True
    return _package(obj) in _STAYING_PACKAGES


def _call(target: Any, name: str | None, arguments: tuple[Any, ...], keywords: dict[str, Any]) -> Any:
    """Call `target`, or its method `name`."""
    return (target if name is None else getattr(target, name))(*arguments, **keywords)


def _iterate(target: Iterable[Any]) -> Iterator[Any]:
    """An iterator over `target` that stays here: a generator, where iter() can give one that would be copied."""
    return target if isinstance(target, types.GeneratorType) else (item for item in target)


_OPERATIONS: dict[str, Callable[..., Any]] = {
    "get": getattr,
    "set": setattr,
    "call": _call,
    "bool": bool,
    "len": len,
    "iter": _iterate,
    "next": next,
    "getitem": operator.getitem,
    "setitem": operator.setitem,
    "delitem": operator.delitem,
}


class _RequestUnpickler(pickle.Unpickler):
    """Unpickles a request: a handle comes out as the object kept under it, and a buffer's place as the buffer."""

    def __init__(self, file: io.BytesIO, objects: dict[int, Any], buffers: list[ctypes.Array[ctypes.c_char]]) -> None:
        super().__init__(file)
        self._objects = objects
        self._buffers = buffers

    @override
    def persistent_load(self, pid: int | tuple[str, int]) -> Any:
        return self._buffers[pid[1]] if isinstance(pid, tuple) else self._objects[pid]


def _receive(channel: Channel, size: int) -> ctypes.Array[ctypes.c_char]:
    """A buffer of `size` bytes that follows a request, gathered from its messages into memory taken once."""
    buffer = (ctypes.c_char * size)()
    with memoryview(buffer) as view:
        received = 0
        while received < size:
            received += channel.recv_bytes_into(view[received : received + CHUNK])
    return buffer


class _ReplyPickler(pickle.Pickler):
    """Pickles a reply: an object that stays here goes in as a new handle to it, with the name of its type."""

    def __init__(self, file: io.BytesIO, server: "_Server", staying: object) -> None:
        super().__init__(file, protocol=5)
        self._server = server
        self._staying = staying  # an object that stays here even if it could be copied
        self.new_handles: list[int] = []

    @override
    def persistent_id(self, obj: object) -> tuple[int, str] | None:
        if obj is not self._staying and not _stays(obj):
            return None
        handle = next(self._server.handles)
        self._server.objects[handle] = obj
        self.new_handles.append(handle)
        kind = type(obj)
        return handle, f"{kind.__module__}.{kind.__qualname__}"


class _BoundedBuffer(io.BytesIO):
    """A buffer that refuses to hold more than `limit` bytes: a result over the limit fails as it is pickled,
    before a copy of it costs as much as the result again."""

    def __init__(self, limit: int) -> None:
        super().__init__()
        self._limit = limit

    @override
    def write(self, data: Any) -> int:
        if self.tell() + memoryview(data).nbytes > self._limit:
            raise ResultTooLarge(f"the result is over the limit of {self._limit} bytes when copied")
        return super().write(data)


class _ErrorPickler(pickle.Pickler):
    """Pickles an error to be raised in the calling process, which must not need pypdfium2 to unpickle it: no
    part of it can be pypdfium2's, neither its type nor anything it carries."""

    @override
    def persistent_id(self, obj: object) -> None:
        if _package(obj) in _PDFIUM_PACKAGES:
            raise pickle.PicklingError("pypdfium2's own")


class _Server:
    """The objects the calling process holds handles to, and the answers to its requests on them."""

    def __init__(self) -> None:
        self.objects: dict[int, Any] = {PDFIUM: pdfium}
        self.objects[READER] = _Reader(self.objects)
        self.handles = itertools.count(FIRST)

    def answer(self, channel: Channel) -> bytes | memoryview:
        """The reply to the next request on `channel`. EOFError once the calling process has closed its end."""
        stream = io.BytesIO(channel.recv_bytes())
        # The header comes first and apart, to be read even if the rest cannot be: the most bytes the reply may be,
        # the handles the calling process has dropped, and the size of each buffer that follows the request, which
        # the request unpickles as received: a document given as bytes is held once.
        limit, dropped, sizes = pickle.load(stream)
        buffers = [_receive(channel, size) for size in sizes]
        for handle in dropped:
            self.objects.pop(handle, None)
        try:
            op, *arguments = _RequestUnpickler(stream, self.objects, buffers).load()
            return self._result_reply(_OPERATIONS[op](*arguments), limit)
        except pdfium.PdfiumError as error:
            return _error_reply(Damaged(str(error)), limit)
        except Exception as error:
            return _error_reply(error, limit)

    def _result_reply(self, result: Any, limit: int) -> memoryview:
        """The reply that gives `result`, in at most `limit` bytes."""
        try:
            return self._pickle_result(result, _NOTHING, limit)
        except ResultTooLarge:
            raise
        except Exception:
            # It cannot be copied to the calling process: keep all of it here.
            return self._pickle_result(result, result, limit)

    def _pickle_result(self, result: Any, staying: object, limit: int) -> memoryview:
        buffer = _BoundedBuffer(limit)
        reply = _ReplyPickler(buffer, self, staying)
        try:
            reply.dump(("ok", result))
        except BaseException:
            self._drop(reply.new_handles)
            raise
        return buffer.getbuffer()

    def _drop(self, handles: list[int]) -> None:
        for handle in handles:
            del self.objects[handle]


def _error_reply(error: Exception, limit: int) -> bytes | memoryview:
    """The reply that raises `error` in the calling process, in at most `limit` bytes: as itself, unless it is
    pypdfium2's, or carries something of pypdfium2's, which would have pypdfium2 imported there to be unpickled.
    The traceback it has here goes with it, as text, for the caller to see where it was raised. A `PdfError` goes
    without one: it says what is wrong with the document, which no frame here adds to.
    An error over the limit fails as it is pickled, as a result does, and raises `ResultTooLarge` instead."""
    raised_at = None if isinstance(error, PdfError) else "".join(traceback.format_exception(error))
    try:
        try:
            return _pickle_error(_ErrorPickler, error, raised_at, limit)
        except ResultTooLarge:
            raise
        except Exception:
            stand_in = RuntimeError(f"{type(error).__qualname__}: {error}")
            return _pickle_error(pickle.Pickler, stand_in, raised_at, limit)
    except ResultTooLarge:
        too_large = ResultTooLarge(f"the error is over the limit of {limit} bytes when copied")
        return pickle.dumps(("raise", too_large, None))


def _pickle_error(pickler: type[pickle.Pickler], error: Exception, raised_at: str | None, limit: int) -> memoryview:
    buffer = _BoundedBuffer(limit)
    pickler(buffer).dump(("raise", error, raised_at))
    return buffer.getbuffer()


def _find_fonts() -> None:
    """Have PDFium find the system's fonts now. It otherwise does at the first page that names a font it
    does not carry, once a process, and that page waits some 15 ms for it."""
    document = raw.FPDF_CreateNewDocument()
    font = raw.FPDFText_LoadStandardFont(document, b"Helvetica")
    if font:
        raw.FPDFFont_Close(font)
    raw.FPDF_CloseDocument(document)


def _serve(channel: Channel) -> None:
    """Answer requests until the calling process closes its end."""
    server = _Server()
    if not channel.poll(0):
        # No document is waiting: this is a spare, started ahead of one, and has the time.
        _find_fonts()
    while True:
        try:
            reply = server.answer(channel)
        except EOFError:
            return
        channel.send_bytes(reply)
        del reply  # not held while the next request waits, nor counted in its memory


def _end_first_when_memory_runs_out() -> None:
    """Have Linux end this process before any other when the system, or the container, runs out of memory. Left
    to itself the kernel ends the largest process, which may be the calling one; this way it stays, and its call
    raises `Crashed`. Any process may raise its own score. Where /proc cannot be written, the kernel chooses as
    it would have."""
    with suppress(OSError), open("/proc/self/oom_score_adj", "w") as score:
        score.write("1000")


def _end_with_parent() -> None:
    """End this process when the calling process is gone, even in the middle of a PDFium call.

    The calling process holds the other end of the standard input and never
    writes to it, so the read returns only when that end closes. ctypes
    releases the interpreter lock around a foreign call, so this thread runs
    during one.
    """
    try:
        os.read(0, 1)
    finally:
        os._exit(0)


if __name__ == "__main__":
    # pypdfium2 warns about each XFA form it cannot load, on a standard error that is the calling process's.
    logging.getLogger("pypdfium2").setLevel(logging.ERROR)
    # Ctrl-C reaches every process of the foreground group; the calling process alone ends this one.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if sys.platform == "linux":
        _end_first_when_memory_runs_out()
    threading.Thread(target=_end_with_parent, daemon=True).start()
    _serve(Channel(int(sys.argv[1])))
