"""pypdfium2's own API, used through the worker."""

import ctypes
import gc
from pathlib import Path

import pytest
from conftest import Pdfs

import pdfguard


def test_the_document_is_as_pypdfium2_has_it(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("report")) as document:
        assert document.pdf.get_metadata_dict(skip_empty=True) == {"Title": "Quarterly report", "Author": "A. Clerk"}
        assert document.pdf.get_page_size(0) == (612, 792)
        assert [document.pdf.get_page_label(index) for index in range(3)] == ["i", "ii", "iii"]
        outline = [(item.level, item.get_title(), item.get_dest().get_index()) for item in document.pdf.get_toc()]
        assert outline == [(0, "Summary", 0), (0, "Appendix", 2)]
        texts = [page.get_textpage().get_text_bounded() for page in document.pdf]
        assert texts == ["Page one of the report", "Page two of the report", "Page three of the report"]


def test_the_raw_api_takes_what_the_helpers_give(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("report")) as document:
        raw = document.pdfium.raw
        textpage = document.pdf[2].get_textpage()
        assert raw.FPDFText_CountChars(textpage) == len("Page three of the report")


def test_a_bitmap_of_pypdfium2s_is_read_where_it_lies(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("drawing")) as document:
        bitmap = document.pdf[0].render(grayscale=True)
        assert (bitmap.width, bitmap.height) == (100, 50)
        assert bitmap.buffer[10 * bitmap.stride + 10] == 0  # the black half
        assert bitmap.buffer[40 * bitmap.stride + 75] == 255  # blank, below the red quarter


def test_errors_in_the_worker_are_raised_here(pdf: Pdfs, tmp_path: Path) -> None:
    letter = tmp_path / "letter.pdf"
    letter.write_bytes(b"%PDF-1.7\nDear reader,\n")
    with pdfguard.open(pdf("report")) as document:
        worker = document.worker_pids
        with pytest.raises(AttributeError):
            document.pdfium.no_such_function()
        with pytest.raises(pdfguard.Damaged):
            document.pdfium.PdfDocument(letter)
        assert document.worker_pids == worker


def test_an_error_in_the_worker_brings_the_traceback_it_had_there(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("report")) as document:
        with pytest.raises(ctypes.ArgumentError) as bad_argument:
            document.pdf.get_page_size("first")
        assert "in get_page_size" in str(bad_argument.value.__cause__)  # the function of pypdfium2's that raised it


def test_what_a_lost_worker_held_is_lost_and_the_document_reads_on(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("explosive"), limits=pdfguard.Limits(memory_mib=256)) as document:
        pdf_ = document.pdf
        before = pdf_[0]
        with pytest.raises(pdfguard.MemoryExceeded):
            pdf_.get_page(1)  # loading the page is what costs
        with pytest.raises(pdfguard.Stale):
            before.get_textpage()
        after = pdf_[2]
        assert after.get_textpage().get_text_bounded() == "After"
        with pytest.raises(pdfguard.MemoryExceeded):
            pdf_.get_page(1)
        with pytest.raises(pdfguard.Stale):  # the second worker's, now that a third has replaced it
            after.get_textpage()


def test_a_worker_is_not_recycled_from_under_what_the_caller_holds(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("report"), limits=pdfguard.Limits(recycle_mib=100)) as document:
        page = document.pdf[0]
        bitmap = page.render(scale=12)  # 209 MiB, kept in the worker, which is then over the recycle limit
        worker = document.worker_pids
        assert document.text(1) == "Page two of the report"
        assert document.worker_pids == worker
        assert page.get_textpage().get_text_bounded() == "Page one of the report"
        del page, bitmap
        assert document.text(1) == "Page two of the report"
        assert document.worker_pids != worker


def test_a_worker_held_past_halfway_to_the_memory_limit_is_recycled(pdf: Pdfs) -> None:
    # Kept for what the caller holds up to halfway from the recycle limit to the memory limit: 210 MiB.
    with pdfguard.open(pdf("report"), limits=pdfguard.Limits(memory_mib=320, recycle_mib=100)) as document:
        page = document.pdf[0]
        bitmap = page.render(scale=12)  # 209 MiB, which puts the worker past that
        worker = document.worker_pids
        assert document.text(1) == "Page two of the report"
        assert document.worker_pids != worker
        with pytest.raises(pdfguard.Stale):
            bitmap.get_size()


def test_memory_exceeded_says_the_worker_was_kept_for_what_the_caller_holds(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("report"), limits=pdfguard.Limits(memory_mib=320, recycle_mib=100)) as document:
        page = document.pdf[0]
        bitmap = page.render(scale=8)  # 93 MiB: past the recycle limit, short of halfway to the memory limit
        with pytest.raises(pdfguard.MemoryExceeded, match=r"kept past recycle_mib for \d+ objects the caller holds"):
            page.render(scale=16)
        del bitmap


def test_what_the_caller_drops_into_a_reference_cycle_is_let_go(pdf: Pdfs) -> None:
    # With the cyclic garbage collector off, only pdfguard's own run of it frees the cycle.
    gc.disable()
    try:
        with pdfguard.open(pdf("report"), limits=pdfguard.Limits(recycle_mib=100)) as document:
            cycle: list[object] = [
                document.pdf[0].render(scale=12)
            ]  # 209 MiB, which puts the worker over the recycle limit
            cycle.append(cycle)
            worker = document.worker_pids
            del cycle
            assert document.text(1) == "Page two of the report"
            assert document.worker_pids != worker
    finally:
        gc.enable()


def test_an_attribute_reads_as_the_worker_has_it_even_set_over_a_method(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("report")) as document:
        label = document.pdf.get_page_label
        document.pdf.get_page_label = "set over the method"  # ty: ignore[invalid-assignment]
        assert document.pdf.get_page_label == "set over the method"
        assert label(1) == "ii"


def test_an_error_over_the_result_limit_fails_and_the_worker_stays(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("report"), limits=pdfguard.Limits(max_result_mib=1)) as document:
        worker = document.worker_pids
        with pytest.raises(pdfguard.ResultTooLarge):
            getattr(document.pdfium, "x" * 2**21)  # an AttributeError that names it
        assert document.worker_pids == worker


def test_a_result_over_the_limit_fails_and_the_worker_stays(pdf: Pdfs) -> None:
    with pdfguard.open(pdf("wordy"), limits=pdfguard.Limits(max_result_mib=1)) as document:
        page = document.pdf[0]
        with pytest.raises(pdfguard.ResultTooLarge):
            document.pdf.get_metadata_dict()
        assert page.get_textpage().get_text_bounded() == "Brief"


def test_the_result_limit_does_not_bound_a_pages_text(pdf: Pdfs) -> None:
    limits = pdfguard.Limits(max_result_mib=1, max_text_chars=2**21)
    with pdfguard.open(pdf("lengthy"), limits=limits) as document:
        assert document.text(0).count("x") == 33 * 32_000
