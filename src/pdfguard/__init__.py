"""Read PDFs with pypdfium2 without letting one take the calling process down.

PDFium runs in worker processes, one for each open document unless it is opened
with more (`max_workers=`), each under a time limit and a memory limit. A document
or page that cannot be read within them raises a `PdfError`; the document's
other pages stay readable.

    import pdfguard

    with pdfguard.open("report.pdf") as document:
        for index in range(len(document)):
            try:
                text = document.text(index)
                bitmap = document.render(index, long_edge=1024)
            except pdfguard.PdfError as error:
                ...  # this page only

        document.pdf  # the document as pypdfium2 has it, in the worker
"""

from pdfguard._document import Bitmap, Color, Document
from pdfguard._errors import (
    Crashed,
    Damaged,
    Encrypted,
    MemoryExceeded,
    PdfError,
    ResultTooLarge,
    Stale,
    TextTooLong,
    TimedOut,
    WorkerLost,
)
from pdfguard._process import set_spare_workers
from pdfguard._slot import Limits, Remote

open = Document

__all__ = [
    "Bitmap",
    "Color",
    "Crashed",
    "Damaged",
    "Document",
    "Encrypted",
    "Limits",
    "MemoryExceeded",
    "PdfError",
    "Remote",
    "ResultTooLarge",
    "Stale",
    "TextTooLong",
    "TimedOut",
    "WorkerLost",
    "open",
    "set_spare_workers",
]
