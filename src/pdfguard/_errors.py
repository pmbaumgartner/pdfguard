"""pdfguard's errors. The worker raises those it finds there, and they reach the calling process as themselves:
nothing here imports pypdfium2."""


class PdfError(Exception):
    """A document or page that could not be read. `index` is the page's index,
    as the call was given it, for `Document.text` and `Document.render`, even
    when what failed was opening the document in a new worker for the call;
    None for anything else, such as opening the document or a call on
    pypdfium2's own API."""

    def __init__(self, detail: str, index: int | None = None) -> None:
        super().__init__(detail)
        self.index = index


class WorkerLost(PdfError):
    """The call ended its worker: every object the caller held from it is now
    `Stale`, and the next call starts another. A `Document.render(...,
    partial=True)` gives what had been drawn instead."""


class TimedOut(WorkerLost):
    """The call ran past `Limits.timeout_s`."""


class MemoryExceeded(WorkerLost):
    """The worker held more than `Limits.memory_mib`."""


class Crashed(WorkerLost):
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


class Stale(PdfError):
    """The object was in a worker that has since been replaced: get another from `Document.pdf`."""
