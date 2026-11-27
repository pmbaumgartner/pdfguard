"""Read PDFs with pypdfium2 without letting one take the calling process down.

PDFium runs in worker processes, one for each open document unless it is opened
with more (`workers=`), each under a time limit and a memory limit. A document
or page that cannot be read within them raises a `PdfError`; the document's
other pages stay readable.

    import pdfguard

    with pdfguard.open("report.pdf") as document:
        for index in range(len(document)):
            try:
                text = document.guard.text(index)
                bitmap = document.guard.render(index, long_edge=1024)
            except pdfguard.PdfError as error:
                ...  # this page only

        document.pdf  # the document as pypdfium2 has it, in the worker
"""

from pdfguard._errors import (
    Crashed,
    Damaged,
    Encrypted,
    Lost,
    MemoryExceeded,
    PdfError,
    ResultTooLarge,
    TextTooLong,
    Timeout,
)
from pdfguard._guard import Bitmap, Color, Document, Guard
from pdfguard._process import warm
from pdfguard._session import Limits

open = Document

__all__ = [
    "Bitmap",
    "Color",
    "Crashed",
    "Damaged",
    "Document",
    "Encrypted",
    "Guard",
    "Limits",
    "Lost",
    "MemoryExceeded",
    "PdfError",
    "ResultTooLarge",
    "TextTooLong",
    "Timeout",
    "open",
    "warm",
]
