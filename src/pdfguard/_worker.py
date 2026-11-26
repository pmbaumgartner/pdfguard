"""The worker process: the only place PDFium runs.

The calling process starts it as `python -m pdfguard._worker CHANNEL`, an
inherited file descriptor, or on Windows a handle. It answers one request at a
time on CHANNEL, a JSON object in and a JSON object out, and holds at most one
open document. Its standard input is a pipe that carries nothing, and whose end
says the calling process is gone. A
reply `{"error": kind, "detail": text}` is a failure of the document or page.
Any other exception ends the process, which the calling process reports as a
crash.
"""

import ctypes
import json
import logging
import os
import signal
import sys
import threading
from collections.abc import Generator
from contextlib import closing, contextmanager
from multiprocessing.shared_memory import SharedMemory
from typing import Any

import pypdfium2 as pdfium
import pypdfium2.raw as raw

from pdfguard._wire import Channel

WHITE = 0xFFFFFFFF
# Annotations are drawn, as viewers show them. The limited image cache drops
# decoded images while the page is drawn instead of keeping them all until it
# closes: a page of 400 images peaked at 304 MiB with it and 698 MiB without.
RENDER_FLAGS = raw.FPDF_ANNOT | raw.FPDF_RENDER_LIMITEDIMAGECACHE
# By color: the bitmap format, its bytes per pixel, and the flags that give it.
FORMATS = {
    "gray": (raw.FPDFBitmap_Gray, 1, raw.FPDF_GRAYSCALE),
    "rgb": (raw.FPDFBitmap_BGR, 3, raw.FPDF_REVERSE_BYTE_ORDER),
}


class Failure(Exception):
    """A document or page that cannot be read, as opposed to a worker that broke."""

    def __init__(self, kind: str, detail: str, **more: Any) -> None:
        super().__init__(detail)
        self.reply = {"error": kind, "detail": detail, **more}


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


class Worker:
    def __init__(self) -> None:
        self.document: pdfium.PdfDocument | None = None

    def open(self, path: str, password: str | None) -> dict[str, Any]:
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
        self.document = document
        return {
            "page_count": len(document),
            "pdf_version": document.get_version(),
            "metadata": document.get_metadata_dict(skip_empty=True),
            "tagged": document.is_tagged(),
        }

    @property
    def opened(self) -> pdfium.PdfDocument:
        if self.document is None:
            raise RuntimeError("no document is open")
        return self.document

    def page_size(self, index: int) -> dict[str, Any]:
        # Read from the page's dictionary: its content is not parsed.
        return {"size": self.opened.get_page_size(index)}

    def page_label(self, index: int) -> dict[str, Any]:
        return {"label": self.opened.get_page_label(index)}

    def outline(self, limit: int) -> dict[str, Any]:
        document = self.opened
        pages = range(len(document))
        items = []
        for bookmark in document.get_toc():
            if len(items) == limit:
                break
            destination = bookmark.get_dest()
            page = destination.get_index() if destination else None
            items.append([bookmark.level, bookmark.get_title(), page if page in pages else None])
        return {"items": items}

    def render(self, index: int, width: int, height: int, color: str, segment: str) -> dict[str, Any]:
        bitmap_format, channels, color_flags = FORMATS[color]
        with closing(self.opened[index]) as page, shared_pixels(segment, width * height * channels) as pixels:
            # Rows are packed: the stride is the row's own length, without PDFium's padding to 4 bytes.
            bitmap = raw.FPDFBitmap_CreateEx(width, height, bitmap_format, pixels, width * channels)
            if not bitmap:
                raise RuntimeError(f"PDFium made no {width}x{height} bitmap")
            try:
                flags = RENDER_FLAGS | color_flags
                raw.FPDFBitmap_FillRect(bitmap, 0, 0, width, height, WHITE)
                raw.FPDF_RenderPageBitmap(bitmap, page, 0, 0, width, height, 0, flags)
                # FPDF_ANNOT leaves form fields out: the form environment draws them, over the page.
                if page.formenv:
                    raw.FPDF_FFLDraw(page.formenv, bitmap, page, 0, 0, width, height, 0, flags)
            finally:
                raw.FPDFBitmap_Destroy(bitmap)
        return {}

    def text(self, index: int, max_chars: int) -> dict[str, Any]:
        with closing(self.opened[index]) as page, closing(page.get_textpage()) as textpage:
            count = textpage.count_chars()
            if count > max_chars:
                raise Failure("text_too_long", f"the page has {count} characters, over the limit of {max_chars}")
            return {"text": textpage.get_text_range() if count > 0 else ""}


OPERATIONS = {
    "open": Worker.open,
    "page_size": Worker.page_size,
    "page_label": Worker.page_label,
    "outline": Worker.outline,
    "render": Worker.render,
    "text": Worker.text,
}


def serve(channel: Channel) -> None:
    """Answer requests until the calling process closes its end."""
    worker = Worker()
    while True:
        try:
            request = json.loads(channel.recv_bytes())
        except EOFError:
            return
        operation = OPERATIONS[request.pop("op")]
        try:
            reply = operation(worker, **request)
        except Failure as failure:
            reply = failure.reply
        except pdfium.PdfiumError as error:
            reply = {"error": "damaged", "detail": str(error)}
        channel.send_bytes(json.dumps(reply).encode())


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
