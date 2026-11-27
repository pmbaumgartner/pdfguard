"""The worker process: the only place PDFium runs.

The calling process starts it as `python -m pdfguard._worker CHANNEL`, perhaps
before it has a document for it. CHANNEL is an inherited file descriptor, or on
Windows a handle, and carries one request at a time and its reply, both
pickled. The standard input is a pipe that carries nothing, and whose end says
the calling process is gone.

A request acts on an object held here: it reads or sets an attribute of it,
calls it, or calls one of its methods. What comes of that is copied into the
reply if it can be, as numbers, text, containers and images can. Anything else,
and every object of pypdfium2's or of ctypes', stays here, and the reply
carries a handle to it for later requests to name. Three objects are held under
fixed handles: pdfguard's `Reader`, the pypdfium2 module and, once the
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
import types
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import closing, contextmanager, suppress
from multiprocessing.shared_memory import SharedMemory
from typing import Any

import pypdfium2 as pdfium
import pypdfium2.raw as raw

from pdfguard._errors import Damaged, Encrypted, ResultTooLarge, TextTooLong
from pdfguard._wire import BYTES_PER_PIXEL, CHUNK, FIRST, PDF, PDFIUM, READER, Channel

# Annotations are drawn, as viewers show them. The limited image cache drops
# decoded images while the page is drawn instead of keeping them all until it
# closes: a page of 400 images peaked at 304 MiB with it and 698 MiB without.
RENDER_FLAGS = raw.FPDF_ANNOT | raw.FPDF_RENDER_LIMITEDIMAGECACHE
# By color: the bitmap format, and the flags that give it.
FORMATS = {
    "gray": (raw.FPDFBitmap_Gray, raw.FPDF_GRAYSCALE),
    "rgb": (raw.FPDFBitmap_BGR, raw.FPDF_REVERSE_BYTE_ORDER),
}
PDFIUM_PACKAGES = {"pypdfium2", "pypdfium2_raw"}
# Packages whose objects are never copied to the calling process: pypdfium2's
# would load PDFium there to be unpickled, and ctypes' are addresses in this
# process's memory.
HELD = PDFIUM_PACKAGES | {"ctypes", "_ctypes"}
NOTHING = object()


@contextmanager
def shared_pixels(segment: str, size: int) -> Generator[int]:
    """The address of the first `size` bytes of the calling process's shared memory segment."""
    # Untracked: the segment belongs to the calling process, which removes it.
    memory = SharedMemory(name=segment, track=False)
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


class Reader:
    """pdfguard's own reading of the document: what `Document.render` and `Document.text` ask for."""

    def __init__(self, objects: dict[int, Any]) -> None:
        self.objects = objects

    def open(self, source: str | ctypes.Array, password: str | None) -> None:
        """Open the document, a file's path or the document itself, to be held under the handle PDF. PDFium reads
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
        self.objects[PDF] = document

    @property
    def document(self) -> pdfium.PdfDocument:
        document = self.objects[PDF]
        if document.raw is None:
            raise ValueError("the document was closed in the worker, through Document.pdf")
        return document

    def page(self, index: int) -> tuple[pdfium.PdfDocument, int]:
        """The document, and the index of one of its pages as it has them now: `index`, or counted from the end
        if it is negative."""
        document = self.document
        pages = len(document)
        if not -pages <= index < pages:
            raise IndexError(f"page index {index} is out of range: the document has {pages} pages")
        return document, index % pages

    def page_size(self, index: int) -> tuple[float, float]:
        document, index = self.page(index)
        # Read from the page's dictionary: its content is not parsed.
        return document.get_page_size(index)

    def render(self, index: int, width: int, height: int, color: str, segment: str) -> None:
        """Draw the page into the calling process's shared memory segment, `height` packed rows of `width` pixels,
        over the white the calling process has filled them with."""
        bitmap_format, color_flags = FORMATS[color]
        channels = BYTES_PER_PIXEL[color]
        document, index = self.page(index)
        with closing(document[index]) as page, shared_pixels(segment, width * height * channels) as pixels:
            # Rows are packed: the stride is the row's own length, without PDFium's padding to 4 bytes.
            bitmap = raw.FPDFBitmap_CreateEx(width, height, bitmap_format, pixels, width * channels)
            if not bitmap:
                raise Damaged(f"PDFium made no {width}x{height} bitmap")
            try:
                flags = RENDER_FLAGS | color_flags
                raw.FPDF_RenderPageBitmap(bitmap, page, 0, 0, width, height, 0, flags)
                # FPDF_ANNOT leaves form fields out: the form environment draws them, over the page.
                if page.formenv:
                    raw.FPDF_FFLDraw(page.formenv, bitmap, page, 0, 0, width, height, 0, flags)
            finally:
                raw.FPDFBitmap_Destroy(bitmap)

    def text(self, index: int, max_chars: int) -> str:
        document, index = self.page(index)
        with closing(document[index]) as page, closing(page.get_textpage()) as textpage:
            count = textpage.count_chars()
            if count > max_chars:
                raise TextTooLong(f"the page has {count} characters, over the limit of {max_chars}")
            return textpage.get_text_range() if count > 0 else ""


def package(obj: object) -> str | None:
    """The top-level package of the module that defines `obj`, if it is a class or a function, or else its type."""
    named = isinstance(obj, (type, types.FunctionType, types.BuiltinFunctionType))
    module = (obj if named else type(obj)).__module__
    return module.partition(".")[0] if isinstance(module, str) else None


def stays(obj: object) -> bool:
    """Whether `obj` is held here, with a handle going to the calling process, instead of being copied there."""
    if isinstance(obj, (types.ModuleType, types.GeneratorType, types.MethodType)):
        return True
    return package(obj) in HELD


def call(target: Any, name: str | None, arguments: tuple[Any, ...], keywords: dict[str, Any]) -> Any:
    """Call `target`, or its method `name`."""
    return (target if name is None else getattr(target, name))(*arguments, **keywords)


def iterate(target: Iterable[Any]) -> Iterator[Any]:
    """An iterator over `target` that stays here: a generator, where iter() can give one that would be copied."""
    return target if isinstance(target, types.GeneratorType) else (item for item in target)


def methods(target: object) -> frozenset[str]:
    """The names that are methods of every object of `target`'s type, which the
    calling process can then call without first asking what they are. A class
    is no method: reading one gives the class."""
    kind = type(target)
    return frozenset(
        name for name in dir(kind) if callable(value := getattr(kind, name, None)) and not isinstance(value, type)
    )


# What a request can do with an object: what the calling process asks of a `Remote` for it, an attribute read
# or set, a call, or what Python's own syntax does with it (`len(a)`, `a[b]`, `for b in a`).
OPERATIONS: dict[str, Callable[..., Any]] = {
    "get": getattr,
    "set": setattr,
    "call": call,
    "methods": methods,
    "bool": bool,
    "len": len,
    "iter": iterate,
    "next": next,
    "getitem": operator.getitem,
    "setitem": operator.setitem,
    "delitem": operator.delitem,
}


class Request(pickle.Unpickler):
    """Unpickles a request: a handle comes out as the object held under it, and a buffer's place as the buffer."""

    def __init__(self, file: io.BytesIO, objects: dict[int, Any], buffers: list[ctypes.Array]) -> None:
        super().__init__(file)
        self.objects = objects
        self.buffers = buffers

    def persistent_load(self, pid: int | tuple[str, int]) -> Any:
        return self.buffers[pid[1]] if isinstance(pid, tuple) else self.objects[pid]


def receive(channel: Channel, size: int) -> ctypes.Array:
    """A buffer of `size` bytes that follows a request, gathered from its messages into memory taken once."""
    buffer = (ctypes.c_char * size)()
    with memoryview(buffer) as view:
        received = 0
        while received < size:
            received += channel.recv_bytes_into(view[received : received + CHUNK])
    return buffer


class Reply(pickle.Pickler):
    """Pickles a reply: an object that stays here goes in as a new handle to it, with the name of its type."""

    def __init__(self, file: io.BytesIO, server: "Server", always_held: object) -> None:
        super().__init__(file, protocol=5)
        self.server = server
        self.always_held = always_held  # an object to hold here even if it could be copied
        self.held: list[int] = []

    def persistent_id(self, obj: object) -> tuple[int, str] | None:
        if obj is not self.always_held and not stays(obj):
            return None
        handle = next(self.server.handles)
        self.server.objects[handle] = obj
        self.held.append(handle)
        kind = type(obj)
        return handle, f"{kind.__module__}.{kind.__qualname__}"


class Bounded(io.BytesIO):
    """A buffer that refuses to hold more than `limit` bytes: a result over the limit fails as it is pickled,
    before a copy of it costs as much as the result again."""

    def __init__(self, limit: int) -> None:
        super().__init__()
        self.limit = limit

    def write(self, data: Any) -> int:
        if self.tell() + memoryview(data).nbytes > self.limit:
            raise ResultTooLarge(f"the result is over the limit of {self.limit} bytes when copied")
        return super().write(data)


class ErrorCopy(pickle.Pickler):
    """Pickles an error to be raised in the calling process, which must not need pypdfium2 to unpickle it: no
    part of it can be pypdfium2's, neither its type nor anything it carries."""

    def persistent_id(self, obj: object) -> None:
        if package(obj) in PDFIUM_PACKAGES:
            raise pickle.PicklingError("pypdfium2's own")


class Server:
    """The objects the calling process holds handles to, and the answers to its requests on them."""

    def __init__(self) -> None:
        self.objects: dict[int, Any] = {PDFIUM: pdfium}
        self.objects[READER] = Reader(self.objects)
        self.handles = itertools.count(FIRST)

    def answer(self, channel: Channel) -> bytes | memoryview:
        """The reply to the next request on `channel`. EOFError once the calling process has closed its end."""
        stream = io.BytesIO(channel.recv_bytes())
        # The header comes first and apart, to be read even if the rest cannot be: the most bytes the reply may be,
        # the handles the calling process has dropped, and the size of each buffer that follows the request, which
        # the request unpickles as received: a document given as bytes is held once.
        limit, dropped, sizes = pickle.load(stream)
        buffers = [receive(channel, size) for size in sizes]
        for handle in dropped:
            self.objects.pop(handle, None)
        try:
            op, *arguments = Request(stream, self.objects, buffers).load()
            return self.gives(OPERATIONS[op](*arguments), limit)
        except pdfium.PdfiumError as error:
            reply = raises(Damaged(str(error)))
        except Exception as error:
            reply = raises(error)
        if len(reply) > limit:
            return raises(ResultTooLarge(f"the error is {len(reply)} bytes when copied, over the limit of {limit}"))
        return reply

    def gives(self, result: Any, limit: int) -> memoryview:
        """The reply that gives `result`, in at most `limit` bytes."""
        try:
            return self.pickled(result, NOTHING, limit)
        except ResultTooLarge:
            raise
        except Exception:
            # It cannot be copied to the calling process: hold all of it here.
            return self.pickled(result, result, limit)

    def pickled(self, result: Any, always_held: object, limit: int) -> memoryview:
        buffer = Bounded(limit)
        reply = Reply(buffer, self, always_held)
        try:
            reply.dump(("ok", result))
        except BaseException:
            self.release(reply.held)
            raise
        return buffer.getbuffer()

    def release(self, handles: list[int]) -> None:
        for handle in handles:
            del self.objects[handle]


def raises(error: Exception) -> bytes:
    """The reply that raises `error` in the calling process: as itself, unless it is pypdfium2's, or carries
    something of pypdfium2's, which would have pypdfium2 imported there to be unpickled."""
    buffer = io.BytesIO()
    with suppress(Exception):
        ErrorCopy(buffer).dump(("raise", error))
        return buffer.getvalue()
    return pickle.dumps(("raise", RuntimeError(f"{type(error).__qualname__}: {error}")))


def find_fonts() -> None:
    """Have PDFium find the system's fonts now. It otherwise does at the first page that names a font it
    does not carry, once a process, and that page waits some 15 ms for it."""
    document = raw.FPDF_CreateNewDocument()
    font = raw.FPDFText_LoadStandardFont(document, b"Helvetica")
    if font:
        raw.FPDFFont_Close(font)
    raw.FPDF_CloseDocument(document)


def serve(channel: Channel) -> None:
    """Answer requests until the calling process closes its end."""
    server = Server()
    if not channel.poll(0):
        # No document is waiting: this is a spare, started ahead of one, and has the time.
        find_fonts()
    while True:
        try:
            reply = server.answer(channel)
        except EOFError:
            return
        channel.send_bytes(reply)
        del reply  # not held while the next request waits, nor counted in its memory


def end_with_parent() -> None:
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
    threading.Thread(target=end_with_parent, daemon=True).start()
    serve(Channel(int(sys.argv[1])))
