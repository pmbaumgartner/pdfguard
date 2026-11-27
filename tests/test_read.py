"""What an ordinary document gives back."""

from collections.abc import Callable
from pathlib import Path

import pytest

import pdfguard

Pdfs = Callable[[str], Path]


def test_text_is_the_pages_own(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("report")) as document:
        assert [document.guard.text(index) for index in range(len(document))] == [
            "Page one of the report",
            "Page two of the report",
            "Page three of the report",
        ]


def test_gray_rows_are_packed_and_top_first(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("drawing")) as document:
        bitmap = document.guard.render(0, long_edge=101)  # an odd width, which PDFium would pad
    assert (bitmap.width, bitmap.height, bitmap.color) == (101, 50, "gray")
    assert len(bitmap.data) == 101 * 50

    def pixel(x: int, y: int) -> int:
        return bitmap.data[y * bitmap.width + x]

    assert pixel(10, 10) == pixel(10, 40) == 0  # the black half
    assert pixel(75, 40) == 255  # blank, below the red quarter
    assert 0 < pixel(75, 10) < 255  # red, in gray
    assert bitmap.to_numpy().shape == (50, 101)
    assert bitmap.to_numpy()[10, 75] == bitmap.to_pil().getpixel((75, 10)) == pixel(75, 10)


def test_rgb_pixels_are_red_green_blue(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("drawing")) as document:
        bitmap = document.guard.render(0, dpi=72, color="rgb")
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
        bitmap = document.guard.render(0)
    assert (bitmap.width, bitmap.height) == (200, 200)

    def pixel(x: int, y: int) -> int:
        return bitmap.data[y * bitmap.width + x]

    assert pixel(50, 150) == 0  # the field
    assert pixel(150, 50) == 0  # the annotation
    assert pixel(50, 50) == pixel(150, 150) == 255  # the blank quarters


def test_a_draft_leaves_out_what_is_under_a_pixel_and_draws_the_rest(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("specks")) as document:
        full = document.guard.render(0).to_numpy()
        draft = document.guard.render(0, draft=True).to_numpy()
    specks = [(70, 29), (20, 19), (85, 49)]  # the second in a form, the third the tiny text
    assert all(full[y, x] < 255 and draft[y, x] == 255 for x, y in specks)
    assert sorted((x, y) for y, x in zip(*(full != draft).nonzero(), strict=True)) == sorted(specks)
    assert draft[80, 70] == 0  # the half point a form scales up to 20 pixels


def test_a_draft_leaves_the_page_whole_for_later_reads(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("specks")) as document:
        full, text = document.guard.render(0), document.guard.text(0)
        document.guard.render(0, draft=True)
        assert document.guard.render(0) == full
        assert document.guard.text(0) == text == "x"  # the text a draft leaves out


def test_a_render_over_the_pixel_limit_comes_back_smaller(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("poster"), limits=pdfguard.Limits(max_pixels=1_000_000)) as document:
        bitmap = document.guard.render(0, dpi=300)  # 40,000 pixels square, if drawn as asked
    assert (bitmap.width, bitmap.height) == (1000, 1000)
    assert min(bitmap.data) == 0  # and it is the page, not a blank


def test_a_page_outside_the_document_is_an_index_error(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("report")) as document, pytest.raises(IndexError):
        document.guard.text(3)
