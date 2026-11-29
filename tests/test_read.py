"""What an ordinary document gives back."""

import shutil
import sys
from pathlib import Path

import pytest
from conftest import NEW_WORKER_AFTER_OPENING, Pdfs

import pdfguard


def test_text_is_the_pages_own(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("report")) as document:
        assert [document.text(index) for index in range(len(document))] == [
            "Page one of the report",
            "Page two of the report",
            "Page three of the report",
        ]


def test_gray_rows_are_packed_and_top_first(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("drawing")) as document:
        bitmap = document.render(0, long_edge=101)  # an odd width, which PDFium would pad
    assert (bitmap.width, bitmap.height, bitmap.color) == (101, 50, "gray")
    assert len(bitmap.data) == 101 * 50

    def pixel(x: int, y: int) -> int:
        return bitmap.data[y * bitmap.width + x]

    assert pixel(0, 0) == 0  # drawn from the top-left corner, not a pixel in
    assert pixel(10, 10) == pixel(10, 40) == 0  # the black half
    assert pixel(75, 40) == 255  # blank, below the red quarter
    assert 0 < pixel(75, 10) < 255  # red, in gray
    assert bitmap.to_numpy().shape == (50, 101)
    assert bitmap.to_numpy()[10, 75] == bitmap.to_pil().getpixel((75, 10)) == pixel(75, 10)


def test_a_gray_render_of_a_large_color_image_takes_little_memory(pdf: Pdfs) -> None:
    # PDFium can draw the image in gray as it scales it down, or first copy all 100 megapixels of it to gray.
    with pdfguard.open(pdf("mural"), limits=pdfguard.Limits(memory_mib=128)) as document:
        bitmap = document.render(0, long_edge=60)
    assert 0 < bitmap.data[30 * 60 + 30] < 255  # red, in gray


def test_rgb_pixels_are_red_green_blue(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("drawing")) as document:
        bitmap = document.render(0, dpi=72, color="rgb")
    assert (bitmap.width, bitmap.height) == (100, 50)

    def pixel(x: int, y: int) -> tuple[int, ...]:
        start = (y * bitmap.width + x) * 3
        return tuple(bitmap.data[start : start + 3])

    assert pixel(75, 10) == (255, 0, 0)
    assert pixel(10, 10) == (0, 0, 0)
    assert pixel(75, 40) == (255, 255, 255)
    assert bitmap.to_numpy()[10, 75].tolist() == [255, 0, 0]
    assert bitmap.to_pil().getpixel((75, 10)) == (255, 0, 0)


def test_form_fields_and_annotations_are_drawn(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("form")) as document:
        bitmap = document.render(0)
    assert (bitmap.width, bitmap.height) == (200, 200)

    def pixel(x: int, y: int) -> int:
        return bitmap.data[y * bitmap.width + x]

    assert pixel(50, 150) == 0  # the field
    assert pixel(150, 50) == 0  # the annotation
    assert pixel(50, 50) == pixel(150, 150) == 255  # the blank quarters


def test_a_render_at_a_scale_scales_both_edges(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("drawing")) as document:
        bitmaps = [document.render(0, dpi=144), document.render(0, long_edge=50)]
    assert [(bitmap.width, bitmap.height) for bitmap in bitmaps] == [(200, 100), (50, 25)]


def test_a_render_over_the_pixel_limit_comes_back_smaller(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("poster"), limits=pdfguard.Limits(max_pixels=1_000_000)) as document:
        bitmap = document.render(0, dpi=300)  # 40,000 pixels square, if drawn as asked
    assert (bitmap.width, bitmap.height) == (1000, 1000)
    assert min(bitmap.data) == 0  # and it is the page, not a blank


def test_a_render_of_a_thin_page_stays_within_the_pixel_limit(pdf: Pdfs) -> None:
    # Shrunk to fit, the short edge still rounds up to one pixel, and the long edge gives way for it.
    with pdfguard.open(pdf("ribbon"), limits=pdfguard.Limits(max_pixels=100)) as document:
        bitmap = document.render(0)
    assert (bitmap.width, bitmap.height) == (100, 1)


def test_a_render_given_both_dpi_and_long_edge_is_refused(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("drawing")) as document, pytest.raises(ValueError):
        document.render(0, dpi=72, long_edge=100)


def test_a_page_outside_the_document_is_an_index_error(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("report")) as document:
        for index in (3, -4):
            with pytest.raises(IndexError):
                document.text(index)


def test_a_negative_index_counts_from_the_end(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("report")) as document:
        assert document.text(-1) == "Page three of the report"
        assert document.text(-3) == "Page one of the report"


def test_a_document_opens_from_its_bytes(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("report").read_bytes(), limits=NEW_WORKER_AFTER_OPENING) as document:
        first = document.worker_pids
        assert document.text(0) == "Page one of the report"
        assert document.worker_pids != first
        assert document.text(2) == "Page three of the report"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows takes `..` out of a path before it follows a link")
def test_a_path_back_out_of_a_linked_directory_opens_the_file_the_os_finds(pdf: Pdfs, tmp_path: Path) -> None:
    # `link/..` is the directory the link leads into, not the one the link is in.
    inner = tmp_path / "outer" / "inner"
    inner.mkdir(parents=True)
    shutil.copy(pdf("report"), inner.parent)
    (tmp_path / "link").symlink_to(inner)
    with pdfguard.open(tmp_path / "link" / ".." / "report.pdf") as document:
        assert len(document) == 3


def test_a_document_that_needs_a_password_opens_with_it_in_every_worker(encrypted: Path) -> None:
    with pdfguard.open(encrypted, password="secret", limits=NEW_WORKER_AFTER_OPENING) as document:
        first = document.worker_pids
        assert document.text(0) == ""
        assert document.worker_pids != first
