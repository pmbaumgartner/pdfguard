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
handles of their own: pdfguard's `Reader`, the pypdfium2 module and, once the
reader has opened it, the document.

An exception a request raises is raised again in the calling process. One that
is not an `Exception` ends this process, which the calling process reports as
a crash.
"""

import ctypes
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

from pdfguard._wire import FIRST, PDF, PDFIUM, READER, Channel

# Annotations are drawn, as viewers show them. The limited image cache drops
# decoded images while the page is drawn instead of keeping them all until it
# closes: a page of 400 images peaked at 304 MiB with it and 698 MiB without.
RENDER_FLAGS = raw.FPDF_ANNOT | raw.FPDF_RENDER_LIMITEDIMAGECACHE
# By color: the bitmap format, its bytes per pixel, and the flags that give it.
FORMATS = {
    "gray": (raw.FPDFBitmap_Gray, 1, raw.FPDF_GRAYSCALE),
    "rgb": (raw.FPDFBitmap_BGR, 3, raw.FPDF_REVERSE_BYTE_ORDER),
}
PDFIUM_PACKAGES = {"pypdfium2", "pypdfium2_raw"}
# Packages whose objects are never copied to the calling process: pypdfium2's
# would load PDFium there to be unpickled, and ctypes' are addresses in this
# process's memory.
HELD = PDFIUM_PACKAGES | {"ctypes", "_ctypes"}
NOTHING = object()


class Failure(Exception):
    """A document or page that cannot be read, as opposed to a request that was wrong or a worker that broke."""

    def __init__(self, kind: str, detail: str, **more: Any) -> None:
        super().__init__(detail)
        self.reply = ("fail", kind, detail, more)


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
    """pdfguard's own reading of the document: what `Guard.render` and `Guard.text` ask for."""

    def __init__(self, objects: dict[int, Any]) -> None:
        self.objects = objects
        self.result_limit = 0  # the most bytes a reply to a call on pypdfium2's API may be

    def open(self, path: str, password: str | None, result_limit: int) -> None:
        """Open the document, to be held under the handle PDF, for a calling process that takes
        replies of up to `result_limit` bytes from pypdfium2's API."""
        self.result_limit = result_limit
        try:
            document = pdfium.PdfDocument(path, password=password)
        except OSError as error:
            raise Failure("unreadable", error.strerror or str(error), errno=error.errno) from None
        except pdfium.PdfiumError as error:
            code = getattr(error, "err_code", None)
            if code == raw.FPDF_ERR_FILE:
                raise Failure("unreadable", str(error), errno=None) from None
            locked = code in (raw.FPDF_ERR_PASSWORD, raw.FPDF_ERR_SECURITY)
            raise Failure("encrypted" if locked else "damaged", str(error)) from None
        # Form fields are drawn through a form environment, which has to exist before any page is counted or loaded.
        document.init_forms()
        self.objects[PDF] = document

    @property
    def document(self) -> pdfium.PdfDocument:
        document = self.objects[PDF]
        if document.raw is None:
            raise ValueError("the document was closed in the worker, through Document.pdf")
        return document

    def check(self, index: int) -> pdfium.PdfDocument:
        """The document, once `index` is known to be one of its pages as it has them now."""
        document = self.document
        pages = len(document)
        if not 0 <= index < pages:
            raise IndexError(f"page index {index} is out of range: the document has {pages} pages")
        return document

    def page_size(self, index: int) -> tuple[float, float]:
        # Read from the page's dictionary: its content is not parsed.
        return self.check(index).get_page_size(index)

    def render(self, index: int, width: int, height: int, color: str, segment: str, draft: bool) -> None:
        """Draw the page into the calling process's shared memory segment, `height` packed rows of `width` pixels,
        over the white the calling process has filled them with. A draft leaves out every object of the page that
        would cover less than a pixel each way."""
        bitmap_format, channels, color_flags = FORMATS[color]
        # The page is loaded for this call alone, so what a draft leaves out is left out of nothing else.
        with closing(self.check(index)[index]) as page, shared_pixels(segment, width * height * channels) as pixels:
            if draft:
                leave_out_specks(page, width, height)
            # Rows are packed: the stride is the row's own length, without PDFium's padding to 4 bytes.
            bitmap = raw.FPDFBitmap_CreateEx(width, height, bitmap_format, pixels, width * channels)
            if not bitmap:
                raise Failure("damaged", f"PDFium made no {width}x{height} bitmap")
            try:
                flags = RENDER_FLAGS | color_flags
                raw.FPDF_RenderPageBitmap(bitmap, page, 0, 0, width, height, 0, flags)
                # FPDF_ANNOT leaves form fields out: the form environment draws them, over the page.
                if page.formenv:
                    raw.FPDF_FFLDraw(page.formenv, bitmap, page, 0, 0, width, height, 0, flags)
            finally:
                raw.FPDFBitmap_Destroy(bitmap)

    def text(self, index: int, max_chars: int) -> str:
        with closing(self.check(index)[index]) as page, closing(page.get_textpage()) as textpage:
            count = textpage.count_chars()
            if count > max_chars:
                raise Failure("text_too_long", f"the page has {count} characters, over the limit of {max_chars}")
            return textpage.get_text_range() if count > 0 else ""


def leave_out_specks(page: pdfium.PdfPage, width: int, height: int) -> None:
    """Mark inactive every object of the loaded page, forms and what is inside them included, that would cover
    less than one pixel each way in a bitmap of `width` x `height`. PDFium draws the page as if they were not
    there. The marks belong to this loaded page and go when it is closed: other pages, the document and a page
    loaded again are untouched. Each object carries its own clip and graphics state, so leaving one out changes
    nothing of how another is drawn."""
    page_width, page_height = page.get_size()
    limit = 1 / max(width / page_width, height / page_height)  # one pixel, in points
    box = [ctypes.c_float() for _ in range(4)]
    matrix = raw.FS_MATRIX()
    # Each holder of objects, None for the page itself, with the linear part of the matrix that takes its space
    # to the page's: a form's objects are measured in the form's space.
    holders: list[tuple[Any, tuple[float, float, float, float]]] = [(None, (1.0, 0.0, 0.0, 1.0))]
    while holders:
        form, (a, b, c, d) = holders.pop()
        count = raw.FPDFPage_CountObjects(page) if form is None else raw.FPDFFormObj_CountObjects(form)
        for i in range(count):
            obj = raw.FPDFPage_GetObject(page, i) if form is None else raw.FPDFFormObj_GetObject(form, i)
            if not raw.FPDFPageObj_GetBounds(obj, *box):
                continue
            wide, high = box[2].value - box[0].value, box[3].value - box[1].value
            if abs(a) * wide + abs(c) * high < limit and abs(b) * wide + abs(d) * high < limit:
                raw.FPDFPageObj_SetIsActive(obj, False)
            elif raw.FPDFPageObj_GetType(obj) == raw.FPDF_PAGEOBJ_FORM and raw.FPDFPageObj_GetMatrix(obj, matrix):
                e, f, g, h = matrix.a, matrix.b, matrix.c, matrix.d
                holders.append((obj, (e * a + f * c, e * b + f * d, g * a + h * c, g * b + h * d)))


def stays(obj: object) -> bool:
    """Whether `obj` is held here, with a handle going to the calling process, instead of being copied there."""
    if isinstance(obj, (types.ModuleType, types.GeneratorType, types.MethodType)):
        return True
    named = isinstance(obj, (type, types.FunctionType, types.BuiltinFunctionType))
    module = (obj if named else type(obj)).__module__
    return isinstance(module, str) and module.partition(".")[0] in HELD


def call(target: Any, name: str | None, arguments: tuple[Any, ...], keywords: dict[str, Any]) -> Any:
    """Call `target`, or its method `name`."""
    return (target if name is None else getattr(target, name))(*arguments, **keywords)


def do(name: str, arguments: tuple[Any, ...]) -> Any:
    """What Python's own syntax does with an object: `len(a)`, `a[b]`, `for b in a`."""
    return DOINGS[name](*arguments)


def iterate(target: Iterable[Any]) -> Iterator[Any]:
    """An iterator over `target` that stays here: a generator, where iter() can give one that would be copied."""
    return (item for item in target)


def methods(target: object) -> frozenset[str]:
    """The names that are methods of every object of `target`'s type, which the
    calling process can then call without first asking what they are."""
    kind = type(target)
    return frozenset(name for name in dir(kind) if callable(getattr(kind, name, None)))


DOINGS: dict[str, Callable[..., Any]] = {
    "bool": bool,
    "len": len,
    "iter": iterate,
    "next": next,
    "getitem": operator.getitem,
    "setitem": operator.setitem,
    "delitem": operator.delitem,
}
OPERATIONS: dict[str, Callable[..., Any]] = {"get": getattr, "set": setattr, "call": call, "do": do, "methods": methods}


class Request(pickle.Unpickler):
    """Unpickles a request: a handle comes out as the object held under it."""

    def __init__(self, file: io.BytesIO, objects: dict[int, Any]) -> None:
        super().__init__(file)
        self.objects = objects

    def persistent_load(self, pid: int) -> Any:
        return self.objects[pid]


class Reply(pickle.Pickler):
    """Pickles a reply: an object that stays here goes in as a new handle to it, with the name of its type."""

    def __init__(self, file: io.BytesIO, server: "Server", whole: object) -> None:
        super().__init__(file, protocol=5)
        self.server = server
        self.whole = whole  # an object to hold here whatever it is
        self.held: list[int] = []

    def persistent_id(self, obj: object) -> tuple[int, str] | None:
        if obj is not self.whole and not stays(obj):
            return None
        handle = next(self.server.handles)
        self.server.objects[handle] = obj
        self.held.append(handle)
        kind = type(obj)
        return handle, f"{kind.__module__}.{kind.__qualname__}"


class Server:
    """The objects the calling process holds handles to, and the answers to its requests on them."""

    def __init__(self) -> None:
        self.objects: dict[int, Any] = {PDFIUM: pdfium}
        self.reader = self.objects[READER] = Reader(self.objects)
        self.handles = itertools.count(FIRST)

    def answer(self, request: bytes) -> bytes:
        stream = io.BytesIO(request)
        # The handles the calling process has dropped come first and apart, to be read even if the rest cannot be.
        for handle in pickle.load(stream):
            self.objects.pop(handle, None)
        held: list[int] = []
        ours = False  # a call on pdfguard's own reader, whose replies have limits of their own
        try:
            op, *arguments = Request(stream, self.objects).load()
            ours = op == "call" and arguments[0] is self.reader
            reply, held = self.gives(OPERATIONS[op](*arguments))
        except Failure as failure:
            reply = pickle.dumps(failure.reply)
        except pdfium.PdfiumError as error:
            reply = pickle.dumps(("fail", "damaged", str(error), {}))
        except Exception as error:
            reply = raises(error)
        limit = self.reader.result_limit
        if not ours and len(reply) > limit:
            self.release(held)
            detail = f"the result is {len(reply)} bytes when copied, over the limit of {limit}"
            return pickle.dumps(("fail", "too_large", detail, {}))
        return reply

    def gives(self, result: Any) -> tuple[bytes, list[int]]:
        """The reply that gives `result`, and the handles it gives out."""
        try:
            return self.pickled(result, NOTHING)
        except Exception:
            # It cannot be copied to the calling process: hold all of it here.
            return self.pickled(result, result)

    def pickled(self, result: Any, whole: object) -> tuple[bytes, list[int]]:
        buffer = io.BytesIO()
        reply = Reply(buffer, self, whole)
        try:
            reply.dump(("ok", result))
        except BaseException:
            self.release(reply.held)
            raise
        return buffer.getvalue(), reply.held

    def release(self, handles: list[int]) -> None:
        for handle in handles:
            del self.objects[handle]


def raises(error: Exception) -> bytes:
    """The reply that raises `error` in the calling process."""
    # An exception of pypdfium2's would have pypdfium2 imported there to be unpickled.
    if type(error).__module__.partition(".")[0] not in PDFIUM_PACKAGES:
        with suppress(Exception):
            return pickle.dumps(("raise", error))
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
        # No document is waiting: this worker was started ahead of one, and has the time.
        find_fonts()
    while True:
        try:
            request = channel.recv_bytes()
        except EOFError:
            return
        channel.send_bytes(server.answer(request))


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
