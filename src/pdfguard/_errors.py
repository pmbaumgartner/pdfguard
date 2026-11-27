"""pdfguard's errors. The worker raises those it finds there, and they reach the calling process as themselves:
nothing here imports pypdfium2."""


class PdfError(Exception):
    """A document or page that could not be read. `page` is the page's index,
    or None when the failure is the document's, or came of a call on
    pypdfium2's own API."""

    def __init__(self, detail: str, page: int | None = None) -> None:
        super().__init__(detail)
        self.page = page


class Timeout(PdfError):
    """The call ran past `Limits.timeout_s`."""


class MemoryExceeded(PdfError):
    """The worker held more than `Limits.memory_mib`."""


class Crashed(PdfError):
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


class Lost(PdfError):
    """The object was in a worker that has since been replaced: get another from `Document.pdf`."""
