"""PDFs written by hand for the tests: small files, some of them expensive to read."""

import zlib

HELVETICA = b"/Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >>"


class Pdf:
    def __init__(self) -> None:
        self.objects: list[bytes] = [b"", b""]  # the catalog and the page tree, which finish() writes
        self.pages: list[int] = []

    def add(self, body: bytes) -> int:
        """Append an object and return its number."""
        self.objects.append(body)
        return len(self.objects)

    def stream(self, data: bytes, entries: bytes = b"") -> int:
        return self.add(b"<< /Length %d %s >>\nstream\n%s\nendstream" % (len(data), entries, data))

    def page(
        self, content: int | bytes, resources: bytes = b"", box: tuple[int, int] = (612, 792), entries: bytes = b""
    ) -> int:
        contents = content if isinstance(content, int) else self.stream(content)
        number = self.add(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Resources << %s >> /Contents %d 0 R %s >>"
            % (*box, resources, contents, entries)
        )
        self.pages.append(number)
        return number

    def finish(self, catalog: bytes = b"", trailer: bytes = b"") -> bytes:
        kids = b" ".join(b"%d 0 R" % number for number in self.pages)
        self.objects[0] = b"<< /Type /Catalog /Pages 2 0 R %s >>" % catalog
        self.objects[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, len(self.pages))
        out = bytearray(b"%PDF-1.7\n")
        offsets = []
        for number, body in enumerate(self.objects, 1):
            offsets.append(len(out))
            out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
        xref = len(out)
        out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(self.objects) + 1)
        out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
        out += b"trailer\n<< /Size %d /Root 1 0 R %s >>\nstartxref\n%d\n%%%%EOF\n" % (
            len(self.objects) + 1,
            trailer,
            xref,
        )
        return bytes(out)


def text_page(pdf: Pdf, line: str) -> int:
    return pdf.page(b"BT /F1 12 Tf 72 720 Td (%s) Tj ET" % line.encode(), HELVETICA)


def report() -> bytes:
    """Three pages of text, with a title and an author, roman page labels, and
    bookmarks to the first and the last page."""
    pdf = Pdf()
    first, _, last = (text_page(pdf, f"Page {word} of the report") for word in ("one", "two", "three"))
    info = pdf.add(b"<< /Title (Quarterly report) /Author (A. Clerk) >>")
    outline = len(pdf.objects) + 1
    pdf.add(b"<< /Type /Outlines /First %d 0 R /Last %d 0 R /Count 2 >>" % (outline + 1, outline + 2))
    pdf.add(b"<< /Title (Summary) /Parent %d 0 R /Next %d 0 R /Dest [%d 0 R /Fit] >>" % (outline, outline + 2, first))
    pdf.add(b"<< /Title (Appendix) /Parent %d 0 R /Prev %d 0 R /Dest [%d 0 R /Fit] >>" % (outline, outline + 1, last))
    return pdf.finish(b"/Outlines %d 0 R /PageLabels << /Nums [0 << /S /r >>] >>" % outline, b"/Info %d 0 R" % info)


def wordy() -> bytes:
    """One page of text, under a title of over a mebibyte."""
    pdf = Pdf()
    text_page(pdf, "Brief")
    info = pdf.add(b"<< /Title (%s) >>" % (b"x" * (2**20 + 1)))
    return pdf.finish(trailer=b"/Info %d 0 R" % info)


def lengthy() -> bytes:
    """One page of over a mebibyte of text: 33 strings of 32,000 x's, each under PDFium's limit on one string."""
    pdf = Pdf()
    shows = b"(%s) Tj " % (b"x" * 32_000) * 33
    pdf.page(b"BT /F1 12 Tf 72 720 Td %s ET" % shows, HELVETICA)
    return pdf.finish()


def drawing() -> bytes:
    """One page of 100 by 50 points: the left half black, the top right quarter red, the rest blank."""
    pdf = Pdf()
    pdf.page(b"0 g 0 0 50 50 re f 1 0 0 rg 50 25 50 25 re f", box=(100, 50))
    return pdf.finish()


def specks() -> bytes:
    """One page of 100 points square. Drawn at 72 dpi: a black square over its
    lower left quarter, and another of 20 pixels, from (60, 70) down to (80, 90),
    which a form scales up from half a point; a black square of 10 pixels in its
    top left corner, in a form of the page's size; and three things under a
    pixel each way, all of them on their own in the page's white: a speck at
    pixel (70, 29), a speck in that form at pixel (20, 19), and an "x" of 0.3
    points near pixel (85, 49)."""
    pdf = Pdf()
    entries = b"/Type /XObject /Subtype /Form /BBox [%s]"
    small = pdf.stream(b"0 g 0 0 0.5 0.5 re f", entries % b"0 0 1 1")
    whole = pdf.stream(b"0 g 0 90 10 10 re f 20.3 80.3 0.4 0.4 re f", entries % b"0 0 100 100")
    content = b"0 g 0 0 50 50 re f 70.3 70.3 0.4 0.4 re f /W Do q 40 0 0 40 60 10 cm /S Do Q BT /F1 0.3 Tf 85.2 50.2 Td (x) Tj ET"
    pdf.page(content, HELVETICA + b" /XObject << /S %d 0 R /W %d 0 R >>" % (small, whole), box=(100, 100))
    return pdf.finish()


def form() -> bytes:
    """One page of 200 points square, blank but for a text field over its lower
    left quarter and a square annotation over its upper right quarter, both of
    which appear as solid black."""
    pdf = Pdf()
    black = pdf.stream(b"0 g 0 0 100 100 re f", b"/Type /XObject /Subtype /Form /BBox [0 0 100 100]")
    field = pdf.add(
        b"<< /Type /Annot /Subtype /Widget /FT /Tx /T (name) /V (A. Clerk) /Rect [0 0 100 100] /F 4 /AP << /N %d 0 R >> >>"
        % black
    )
    square = pdf.add(b"<< /Type /Annot /Subtype /Square /Rect [100 100 200 200] /F 4 /AP << /N %d 0 R >> >>" % black)
    pdf.page(b"", box=(200, 200), entries=b"/Annots [%d 0 R %d 0 R]" % (field, square))
    return pdf.finish(b"/AcroForm << /Fields [%d 0 R] >>" % field)


def poster() -> bytes:
    """One page of 9,600 points square: at 300 dpi, a bitmap of 1.6 gigapixels."""
    pdf = Pdf()
    pdf.page(b"0 g 400 600 2000 1500 re f", box=(9600, 9600))
    return pdf.finish()


def explosive() -> bytes:
    """Three pages. The second draws a million rectangles through six levels of
    nested forms, which costs PDFium seconds and over a gigabyte to load. The
    others are ordinary text."""
    pdf = Pdf()
    text_page(pdf, "Before")
    form = pdf.stream(b"0 0 10 10 re f", b"/Type /XObject /Subtype /Form /BBox [0 0 612 792]")
    for _ in range(6):
        entries = b"/Type /XObject /Subtype /Form /BBox [0 0 612 792] /Resources << /XObject << /F %d 0 R >> >>" % form
        form = pdf.stream(b"/F Do " * 10, entries)
    pdf.page(b"/F Do", b"/XObject << /F %d 0 R >>" % form)
    text_page(pdf, "After")
    return pdf.finish()


def bomb() -> bytes:
    """Two pages. The first's content is a few hundred bytes that inflate, in
    two rounds, to 512 MiB of spaces. The second is ordinary text."""
    pdf = Pdf()
    inner = zlib.compressobj()
    megabyte = b" " * 2**20
    once = b"".join([*(inner.compress(megabyte) for _ in range(512)), inner.flush()])
    pdf.page(pdf.stream(zlib.compress(once), b"/Filter [/FlateDecode /FlateDecode]"))
    text_page(pdf, "After")
    return pdf.finish()


def gallery() -> bytes:
    """Two pages. The first draws a black band across the top 50 points of its
    612 by 792, at once, then places 200 separate images of 16 megapixels each
    below it, seconds of decoding that needs little memory at any moment. The
    second is ordinary text."""
    pdf = Pdf()
    samples = zlib.compress(bytes(4000 * 4000))
    entries = b"/Type /XObject /Subtype /Image /Width 4000 /Height 4000 /ColorSpace /DeviceGray /BitsPerComponent 8"
    images = [pdf.stream(samples, entries + b" /Filter /FlateDecode") for _ in range(200)]
    names = b" ".join(b"/I%d %d 0 R" % (i, number) for i, number in enumerate(images))
    draws = b"".join(b"q 28 0 0 28 %d %d cm /I%d Do Q " % (20 + i % 20 * 28, 30 + i // 20 * 30, i) for i in range(200))
    pdf.page(b"0 g 0 742 612 50 re f " + draws, b"/XObject << %s >>" % names)
    text_page(pdf, "After")
    return pdf.finish()
