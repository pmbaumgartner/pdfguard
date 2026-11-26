"""Read PDFs with pypdfium2 without letting one take the calling process down.

PDFium runs in a worker process, one for each open document, under a time limit
and a memory limit. A document or page that cannot be read within them raises a
`PdfError`; the document's other pages stay readable.

    import pdfguard

    with pdfguard.open("report.pdf") as document:
        for index in range(len(document)):
            try:
                text = document.text(index)
                bitmap = document.render(index, max_edge=1024)
            except pdfguard.PdfError as error:
                ...  # this page only
"""

from pdfguard._guard import (
    Bitmap,
    Color,
    Crashed,
    Damaged,
    Document,
    Encrypted,
    Info,
    Limits,
    MemoryExceeded,
    OutlineItem,
    PdfError,
    TextTooLong,
    Timeout,
)

open = Document

__all__ = [
    "Bitmap",
    "Color",
    "Crashed",
    "Damaged",
    "Document",
    "Encrypted",
    "Info",
    "Limits",
    "MemoryExceeded",
    "OutlineItem",
    "PdfError",
    "TextTooLong",
    "Timeout",
    "open",
]
