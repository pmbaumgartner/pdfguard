"""Spike only: writes PDFs that are expensive in one known way each, to try recoveries on.

    uv run python scripts/spike_pdfs.py DIRECTORY [NAME...]

Each has one page, letter-sized unless said. The images are a made-up page of
"text" lines and a gradient block, so that a degraded drawing can be compared
with the full one.
"""

import io
import sys
import zlib
from collections.abc import Callable
from pathlib import Path

import numpy
from PIL import Image, TiffImagePlugin

sys.path.insert(0, str(Path(__file__).parent.parent / "tests"))

from pdfs import HELVETICA, Pdf  # ty: ignore[import-not-found]

Image.MAX_IMAGE_PIXELS = None
LETTER_100MP = (8500, 11000)  # letter at 1000 dpi: 93.5 megapixels
LETTER_374MP = (17000, 22000)  # at 2000 dpi


def scan(size: tuple[int, int], seed: int = 0) -> numpy.ndarray:
    """A gray page: rows of dark "words" on white, and a block that shades from dark to light."""
    width, height = size
    rng = numpy.random.default_rng(seed)
    page = numpy.full((height, width), 255, numpy.uint8)
    line = height // 80
    for top in range(2 * line, height - 2 * line, line):
        left = width // 12
        while left < width - width // 6:
            word = int(rng.integers(width // 60, width // 12))
            page[top : top + line // 2, left : left + word] = int(rng.integers(0, 80))
            left += word + width // 100
    block = numpy.linspace(40, 220, width // 3, dtype=numpy.uint8)
    page[height // 2 : height // 2 + height // 6, width // 3 : width // 3 + width // 3] = block[None, :]
    return page


def image_page(size: tuple[int, int], data: bytes, entries: bytes, more: Callable[[Pdf], bytes] | None = None) -> bytes:
    pdf = Pdf()
    extra = more(pdf) if more else b""
    head = b"/Type /XObject /Subtype /Image /Width %d /Height %d " % size
    image = pdf.stream(data, head + entries + extra)
    pdf.page(
        b"q 612 0 0 792 0 0 cm /I Do Q BT /F1 24 Tf 72 740 Td (Over the image) Tj ET",
        b"/XObject << /I %d 0 R >> " % image + HELVETICA,
    )
    return pdf.finish()


def jpeg(image: Image.Image, **options: object) -> bytes:
    out = io.BytesIO()
    image.save(out, "JPEG", quality=75, **options)
    return out.getvalue()


def jpeg_gray(size: tuple[int, int] = LETTER_100MP, **options: object) -> bytes:
    data = jpeg(Image.fromarray(scan(size)), **options)
    return image_page(size, data, b"/ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /DCTDecode")


def jpeg_gray_374mp() -> bytes:
    return jpeg_gray(LETTER_374MP)


def jpeg_rgb(**options: object) -> bytes:
    gray = Image.fromarray(scan(LETTER_100MP))
    data = jpeg(Image.merge("RGB", (gray, gray, gray.point(lambda value: value * 9 // 10))), **options)
    return image_page(LETTER_100MP, data, b"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode")


def jpeg_rgb_progressive() -> bytes:
    return jpeg_rgb(progressive=True)


A4_600DPI = (4960, 7016)  # 34.8 megapixels: an ordinary color scan
SCANNER_PROFILE = "scanner.icc"  # in the output directory, saved by hand: the table-based profile of a real scan


def jpeg_rgb_icc(profile: str, size: tuple[int, int] = A4_600DPI) -> bytes:
    """A color scan tagged with an ICC profile, read from a file of the system's."""
    gray = Image.fromarray(scan(size))
    data = jpeg(Image.merge("RGB", (gray, gray, gray.point(lambda value: value * 9 // 10))))

    def color(pdf: Pdf) -> bytes:
        return b" /ColorSpace [/ICCBased %d 0 R]" % pdf.stream(Path(profile).read_bytes(), b"/N 3")

    return image_page(size, data, b"/BitsPerComponent 8 /Filter /DCTDecode", color)


def jpeg_a4_plain() -> bytes:
    gray = Image.fromarray(scan(A4_600DPI))
    data = jpeg(Image.merge("RGB", (gray, gray, gray.point(lambda value: value * 9 // 10))))
    return image_page(A4_600DPI, data, b"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode")


def jpeg_a4_icc_srgb() -> bytes:
    return jpeg_rgb_icc("/System/Library/ColorSync/Profiles/sRGB Profile.icc")


def jpeg_a4_icc_adobe() -> bytes:
    return jpeg_rgb_icc("/System/Library/ColorSync/Profiles/AdobeRGB1998.icc")


def jpeg_a4_icc_lut() -> bytes:
    """With the table-based scanner profile of a real scan; the spike took the one in Stressful's poppler-106867-0."""
    return jpeg_rgb_icc(str(Path(sys.argv[1]) / SCANNER_PROFILE))


def jpeg_cmyk() -> bytes:
    gray = Image.fromarray(scan(LETTER_100MP))
    blank = Image.new("L", gray.size, 0)
    # Ink, not light: the page's darkness goes in the black plate.
    data = jpeg(Image.merge("CMYK", (blank, blank, blank, gray.point(lambda value: 255 - value))))
    # Pillow writes Adobe CMYK JPEGs inverted, which the Decode array says.
    entries = b"/ColorSpace /DeviceCMYK /BitsPerComponent 8 /Filter /DCTDecode /Decode [1 0 1 0 1 0 1 0]"
    return image_page(LETTER_100MP, data, entries)


def flate_rows(rows: numpy.ndarray) -> bytes:
    """Rows as PNG's predictor has them, each after a byte that says it is unfiltered."""
    packer = zlib.compressobj(1)
    parts = []
    for start in range(0, rows.shape[0], 256):
        band = rows[start : start + 256]
        tagged = numpy.zeros((band.shape[0], band.shape[1] + 1), numpy.uint8)
        tagged[:, 1:] = band
        parts.append(packer.compress(tagged.tobytes()))
    parts.append(packer.flush())
    return b"".join(parts)


def flate_gray(size: tuple[int, int] = LETTER_100MP) -> bytes:
    entries = (
        b"/ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /FlateDecode /DecodeParms << /Predictor 15 /Columns %d >>"
    )
    return image_page(size, flate_rows(scan(size)), entries % size[0])


def flate_gray_374mp() -> bytes:
    return flate_gray(LETTER_374MP)


def flate_rgb() -> bytes:
    gray = scan(LETTER_100MP)
    rows = numpy.repeat(gray, 3, axis=1)  # three equal samples a pixel
    entries = (
        b"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode "
        b"/DecodeParms << /Predictor 15 /Colors 3 /Columns %d >>"
    )
    return image_page(LETTER_100MP, flate_rows(rows), entries % LETTER_100MP[0])


def flate_indexed() -> bytes:
    """A palette image, as many scanners write: 8 bits a pixel through 256 RGB colors."""
    palette = bytes(value for level in range(256) for value in (level, level, level * 9 // 10))
    entries = (
        b"/ColorSpace [/Indexed /DeviceRGB 255 <%s>] /BitsPerComponent 8 /Filter /FlateDecode "
        b"/DecodeParms << /Predictor 15 /Columns %d >>"
    )
    return image_page(LETTER_100MP, flate_rows(scan(LETTER_100MP)), entries % (palette.hex().encode(), LETTER_100MP[0]))


def jpx_gray() -> bytes:
    out = io.BytesIO()
    Image.fromarray(scan(LETTER_100MP)).save(
        out, "JPEG2000", quality_mode="rates", quality_layers=[20], num_resolutions=6
    )
    return image_page(LETTER_100MP, out.getvalue(), b"/Filter /JPXDecode")


def ccitt(size: tuple[int, int] = LETTER_374MP) -> bytes:
    """A bilevel scan in fax Group 4, as one strip."""
    bilevel = Image.fromarray(scan(size) > 128)
    # One strip: a strip is coded on its own, and PDF takes one coding.
    TiffImagePlugin.STRIP_SIZE = 2**40  # ty: ignore[invalid-assignment]
    out = io.BytesIO()
    bilevel.save(out, "TIFF", compression="group4")
    tiff = Image.open(io.BytesIO(out.getvalue()))
    assert isinstance(tiff, TiffImagePlugin.TiffImageFile)
    (offset,), (length,) = tiff.tag_v2[273], tiff.tag_v2[279]
    entries = (
        b"/ColorSpace /DeviceGray /BitsPerComponent 1 /Filter /CCITTFaxDecode "
        b"/DecodeParms << /K -1 /Columns %d /Rows %d /BlackIs1 %s >>"
    )
    black_is_1 = b"true" if tiff.tag_v2[262] == 0 else b"false"
    return image_page(size, out.getvalue()[offset : offset + length], entries % (*size, black_is_1))


def soft_masked() -> bytes:
    """A 93-megapixel JPEG under a soft mask of the same size, which is decoded too."""
    size = LETTER_100MP
    mask_rows = numpy.full((size[1], size[0]), 255, numpy.uint8)
    mask_rows[:, : size[0] // 8] = 96  # the left edge shows through

    def mask(pdf: Pdf) -> bytes:
        head = b"/Type /XObject /Subtype /Image /Width %d /Height %d " % size
        tail = b"/ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /FlateDecode /DecodeParms << /Predictor 15 /Columns %d >>"
        return b" /SMask %d 0 R" % pdf.stream(flate_rows(mask_rows), head + tail % size[0])

    data = jpeg(Image.fromarray(scan(size)))
    return image_page(size, data, b"/ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /DCTDecode", mask)


def album() -> bytes:
    """300 different 12-megapixel JPEGs on one page, as a contact sheet."""
    pdf = Pdf()
    size = (3000, 4000)
    names, draws = [], []
    for i in range(300):
        data = jpeg(Image.fromarray(scan(size, seed=i)))
        head = b"/Type /XObject /Subtype /Image /Width %d /Height %d " % size
        image = pdf.stream(data, head + b"/ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /DCTDecode")
        names.append(b"/I%d %d 0 R" % (i, image))
        draws.append(b"q 27 0 0 36 %d %d cm /I%d Do Q" % (26 + i % 20 * 28, 100 + i // 20 * 40, i))
    pdf.page(b" ".join(draws), b"/XObject << %s >>" % b" ".join(names))
    return pdf.finish()


def strips() -> bytes:
    """A 93-megapixel scan cut into 2,750 strips of four rows, each an image of its own."""
    pdf = Pdf()
    width, height = LETTER_100MP
    page = scan(LETTER_100MP)
    rows = 4
    names, draws = [], []
    for i, top in enumerate(range(0, height, rows)):
        head = b"/Type /XObject /Subtype /Image /Width %d /Height %d " % (width, rows)
        tail = b"/ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /FlateDecode"
        image = pdf.stream(zlib.compress(page[top : top + rows].tobytes(), 1), head + tail)
        names.append(b"/I%d %d 0 R" % (i, image))
        draws.append(b"q 612 0 0 %f 0 %f cm /I%d Do Q" % (792 * rows / height, 792 - 792 * (top + rows) / height, i))
    pdf.page(b" ".join(draws), b"/XObject << %s >>" % b" ".join(names))
    return pdf.finish()


def flate(pdf: Pdf, content: bytes) -> int:
    return pdf.stream(zlib.compress(content, 1), b"/Filter /FlateDecode")


def vector_map() -> bytes:
    """150,000 stroked polylines of 20 segments: three million segments, as a map or a CAD export has."""
    rng = numpy.random.default_rng(0)
    starts = rng.integers(0, 6120, (150_000, 2)) / 10
    steps = rng.integers(-40, 41, (150_000, 20, 2)) / 10
    points = starts[:, None, :] + numpy.cumsum(steps, axis=1)
    parts = [b"0.2 w"]
    for start, line in zip(starts.tolist(), points.tolist(), strict=True):
        path = " ".join(f"{x:.1f} {y:.1f} l" for x, y in line)
        parts.append(f"{start[0]:.1f} {start[1]:.1f} m {path} S".encode())
    pdf = Pdf()
    pdf.page(flate(pdf, b"\n".join(parts)), HELVETICA)
    return pdf.finish()


def text_lines(count: int) -> bytes:
    """count lines of 70 characters in 2-point type, in layers over one page."""
    rng = numpy.random.default_rng(0)
    letters = rng.integers(97, 123, (count, 70), dtype=numpy.uint8)
    letters[:, ::8] = 32
    parts = [b"BT /F1 2 Tf"]
    for i, line in enumerate(letters):
        x, y = 36 + i // 380 % 6 * 90, 780 - i % 380 * 2
        parts.append(b"1 0 0 1 %d %d Tm (%s) Tj" % (x, y, line.tobytes()))
    parts.append(b"ET")
    pdf = Pdf()
    pdf.page(flate(pdf, b"\n".join(parts)), HELVETICA)
    return pdf.finish()


def text_900k() -> bytes:
    return text_lines(12_800)


def text_3m() -> bytes:
    return text_lines(43_000)


def groups() -> bytes:
    """400 page-sized transparency groups, each drawn half transparent."""
    pdf = Pdf()
    group = pdf.stream(
        b"0.5 g 100 100 400 600 re f",
        b"/Type /XObject /Subtype /Form /BBox [0 0 612 792] /Group << /S /Transparency /I true >>",
    )
    state = b"/ExtGState << /G << /ca 0.02 /CA 0.02 >> >> /XObject << /F %d 0 R >>" % group
    pdf.page(b"/G gs " + b"/F Do " * 400, state)
    return pdf.finish()


def mesh() -> bytes:
    """A shading of 200,000 Gouraud triangles."""
    rng = numpy.random.default_rng(0)
    corners = rng.integers(0, 60000, (200_000, 1, 2)) + rng.integers(0, 3000, (200_000, 3, 2))
    record = numpy.dtype([("flag", "u1"), ("x", ">u2"), ("y", ">u2"), ("rgb", "u1", 3)])
    vertices = numpy.zeros((200_000, 3), record)
    vertices["x"], vertices["y"] = corners[..., 0], corners[..., 1]
    vertices["rgb"] = rng.integers(0, 256, (200_000, 3, 3))
    pdf = Pdf()
    shading = pdf.stream(
        zlib.compress(vertices.tobytes(), 1),
        b"/ShadingType 4 /ColorSpace /DeviceRGB /BitsPerCoordinate 16 /BitsPerComponent 8 /BitsPerFlag 8 "
        b"/Decode [0 612 0 792 0 1 0 1 0 1] /Filter /FlateDecode",
    )
    pdf.page(b"/S sh", b"/Shading << /S %d 0 R >>" % shading)
    return pdf.finish()


CASES: dict[str, Callable[[], bytes]] = {
    function.__name__: function
    for function in (
        jpeg_gray,
        jpeg_gray_374mp,
        jpeg_rgb,
        jpeg_rgb_progressive,
        jpeg_cmyk,
        jpeg_a4_plain,
        jpeg_a4_icc_srgb,
        jpeg_a4_icc_adobe,
        jpeg_a4_icc_lut,
        flate_gray,
        flate_gray_374mp,
        flate_rgb,
        flate_indexed,
        jpx_gray,
        ccitt,
        soft_masked,
        album,
        strips,
        vector_map,
        text_900k,
        text_3m,
        groups,
        mesh,
    )
}


def main() -> None:
    directory = Path(sys.argv[1])
    directory.mkdir(parents=True, exist_ok=True)
    for name in sys.argv[2:] or CASES:
        path = directory / f"{name}.pdf"
        if name == "jpeg_a4_icc_lut" and not (directory / SCANNER_PROFILE).exists():
            print(name, "left out: no", SCANNER_PROFILE, flush=True)
            continue
        if not path.exists():
            path.write_bytes(CASES[name]())
        print(name, path.stat().st_size, flush=True)


if __name__ == "__main__":
    main()
