"""The datasets the benchmark reads: each one's name, what it is, and where its PDFs come from, pinned.

Every pin is checked as the dataset is ingested, and an archive that no longer matches its pin fails its ingest and
leaves the others to finish:

- a commit for a repository;
- a SHA-512 for each Stressful batch;
- a size and MD5 for each OSS-Fuzz corpus, which ClusterFuzz uploads again every day under a new generation that the
  last one's does not outlive, mostly with the same bytes: the pin is to the bytes, and fails once they change;
- a key and size for each Govdocs1 and SafeDocs ZIP;
- a ZIP name for each UNSAFE-DOCS set that is sampled.

Each dataset has its own terms of use: read them before you ingest it.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True, kw_only=True)
class Dataset:
    """PDFs read and reported as one. They come from `archives`, each downloaded whole and checked against its pins;
    or, for an UNSAFE-DOCS set, from `unsafe_set`, whose members are fetched by byte range from every ZIP in the
    bucket that holds it, or only from `unsafe_zips` (corpora-pdf-<stem>.zip) for a sample. TESTS, which has
    neither, is built from tests/pdfs.py.

    An archive has a `name` of its own in the dataset and a `url`, and may have pins (`bytes`, `md5`,
    `sha512`), the `suffixes` of the members to read besides those that start with %PDF (`.pdf` unless given; every
    member if None), and `templates`, for PDFium's testing/ directory, whose .in templates are made into PDFs."""

    description: str
    archives: tuple[dict[str, Any], ...] = ()
    unsafe_set: str | None = None
    unsafe_zips: tuple[str, ...] = ()


TESTS = "pdfguard-tests"
BUCKET = "https://digitalcorpora.s3.amazonaws.com/"
UNSAFE_PREFIX = "corpora/files/CC-MAIN-2021-31-UNSAFE/corpora-pdf/"

_STRESSFUL_URL = "https://labs.pdfa.org/stressful-corpus/pdfs_202011/{batch}.tgz"
_STRESSFUL_SHA512 = {
    "batch1": "8163368737a65febcf95ecba68ba5e05fd0487b1b234a1a36f438d7e6314756e2e0433f33eb0556768e1a45948d585abaa49ade350a1de728e89fc581f5fcde1",
    "batch2": "d96c5e20f4e1d86ab69feb5cd5fc0f651e28eb21ff04f4918e0ff09abbadfd842905240345d77c949d31cb307b3567ad4cf307f5c80688ee90287c69adcdb141",
    "batch3": "a00bbb1e97f101db7686d73c43d3f85f4cdf226bc0ffa84462fc309202bfa7a5fd600c6e2c1a77f9244bed8f7209e548cd9a29cb681919b05a6ebf34c15cbd1b",
    "batch4": "19479a17b5a7171a76274ada7ddd75a065c972e77c08c0b9b3519a109d64664372bf3f3269e3623f4016af3a5f8f5f68efcd36783f5332b234fefc1a6783a9ab",
    "batch5": "f5650ee02b1173139f5a8e3385aa140e2a6a68fcf0c35b8211ed62825b141de2d34e70ee865dddab36cca21e2eae841bb686729dcfa1bf6dc17b706b37b99c16",
    "batch6": "bc90ca4ab204b8ea40001f9c7a0dcbedf201f5164131e688f2fa4938ba12e88adbc7183ca01de3c2f44700a1275195bc8d1916e2c956076ed140a70c70d3306c",
}
_OSS_FUZZ = "https://storage.googleapis.com/{}-backup.clusterfuzz-external.appspot.com/corpus/libFuzzer/{}/public.zip"
# Every .pdf member of 4 of Govdocs1's 1,000 ZIPs and of 4 of SafeDocs' 7,933 untruncated Common Crawl ZIPs, drawn
# with random.Random(20261128).sample(range(1000), 4), then .sample(range(7933), 4) on the sorted S3 listing.
_ZIPS = (
    ("govdocs1", "corpora/files/govdocs1/zipfiles/117.zip", 339_068_746),
    ("govdocs1", "corpora/files/govdocs1/zipfiles/471.zip", 289_307_443),
    ("govdocs1", "corpora/files/govdocs1/zipfiles/751.zip", 312_195_412),
    ("govdocs1", "corpora/files/govdocs1/zipfiles/906.zip", 278_962_255),
    ("safedocs", "corpora/files/CC-MAIN-2021-31-PDF-UNTRUNCATED/zipfiles/0000-0999/0117.zip", 1_623_436_296),
    ("safedocs", "corpora/files/CC-MAIN-2021-31-PDF-UNTRUNCATED/zipfiles/0000-0999/0781.zip", 1_211_993_967),
    ("safedocs", "corpora/files/CC-MAIN-2021-31-PDF-UNTRUNCATED/zipfiles/5000-5999/5240.zip", 1_171_457_358),
    ("safedocs", "corpora/files/CC-MAIN-2021-31-PDF-UNTRUNCATED/zipfiles/6000-6999/6391.zip", 1_500_226_407),
)
# UNSAFE-DOCS: the SafeDocs program's sets, in Digital Corpora's CC-MAIN-2021-31-UNSAFE. These are read in full.
_UNSAFE_SETS = (
    "TA3",
    "evalOne",
    "evalTwo",
    "evalFour",
    "hackathonOne",
    "hackathonOnePrep",
    "hackathonThree",
    "testPDFs",
    "issue-trackers",
)
# These are sampled: 10 of the ZIPs holding each, drawn with random.Random(20261128).sample(keys, 10) from their
# sorted keys, one set after the other.
_UNSAFE_SAMPLED = {
    "evalThree": ("x048", "x131", "x151", "x402", "x433", "x437", "x505", "x595", "x689", "x747"),
    "hackathonTwo": ("x758-03", "x760-03", "x783", "x794", "x826", "x858", "x861", "x899", "x925", "x961"),
}


def _oss_fuzz(project: str, fuzzer: str, size: int, md5: str) -> Dataset:
    url = _OSS_FUZZ.format(project, fuzzer)
    archive = {"name": fuzzer, "url": url, "bytes": size, "md5": md5, "suffixes": None}
    return Dataset(description=f"OSS-Fuzz corpus, {fuzzer}", archives=(archive,))


def _repository(description: str, repository: str, commit: str, **options: Any) -> Dataset:
    url = f"https://codeload.github.com/{repository}/tar.gz/{commit}"
    return Dataset(description=description, archives=({"name": repository.split("/")[1], "url": url, **options},))


def _zips(dataset: str) -> tuple[dict[str, Any], ...]:
    return tuple(
        {"name": Path(key).stem, "url": BUCKET + key, "bytes": size} for each, key, size in _ZIPS if each == dataset
    )


DATASETS: dict[str, Dataset] = {
    TESTS: Dataset(description="pdfguard's own test PDFs, as tests/pdfs.py builds them"),
    "stressful": Dataset(
        description="PDF Association Stressful PDF Corpus (35 issue trackers), all six batches",
        archives=tuple(
            {"name": batch, "url": _STRESSFUL_URL.format(batch=batch), "sha512": sha512}
            for batch, sha512 in _STRESSFUL_SHA512.items()
        ),
    ),
    "unsafe-docs-common-crawl-cmin": Dataset(
        description="UNSAFE-DOCS afl-cmin set from Common Crawl", unsafe_set="common-crawl-cmin"
    ),
    "unsafe-docs-govdocs-cmin": Dataset(
        description="UNSAFE-DOCS afl-cmin set from Govdocs1", unsafe_set="govdocs-cmin"
    ),
    **{f"unsafe-docs-{name}": Dataset(description=f"UNSAFE-DOCS set {name}", unsafe_set=name) for name in _UNSAFE_SETS},
    **{
        f"unsafe-docs-{name}": Dataset(
            description=f"UNSAFE-DOCS set {name}, from {len(zips)} of its ZIPs", unsafe_set=name, unsafe_zips=zips
        )
        for name, zips in _UNSAFE_SAMPLED.items()
    },
    "govdocs1": Dataset(description="Govdocs1, 4 random ZIPs", archives=_zips("govdocs1")),
    "safedocs": Dataset(description="SafeDocs untruncated Common Crawl, 4 random ZIPs", archives=_zips("safedocs")),
    # PDFium's own fuzzing corpus is not public; its testing/ directory has its regression PDFs and the .in templates
    # its fixup_pdf_template.py makes into more.
    "pdfium": Dataset(
        description="PDFium testing/, with its .in templates built",
        archives=(
            {
                "name": "testing",
                "url": "https://pdfium.googlesource.com/pdfium/+archive/31e80351ba22dc50160116aad33e2e5b329b2658/testing.tar.gz",
                "templates": True,
            },
        ),
    ),
    "pdfium-tests": Dataset(
        description="PDFium's pixel tests' PDFs (testing/corpus), at the revision PDFium's DEPS pins",
        archives=(
            {
                "name": "pdfium_tests",
                "url": "https://pdfium.googlesource.com/pdfium_tests/+archive/2bcc4fdc9abe4c4c115c82c486ac4c46f1d474c5.tar.gz",
            },
        ),
    ),
    "verapdf": _repository(
        "veraPDF corpus (PDF/A and PDF/UA cases)", "veraPDF/veraPDF-corpus", "bb75f4f0073d9350dfd058c0162a367e6fadf25e"
    ),
    "pdfjs": _repository("pdf.js test files", "mozilla/pdf.js", "9548d30dd48ac1e23cc4bd7267d987d58d3cda28"),
    # fuzz/qpdf_extra/*.fuzz are inputs OSS-Fuzz found.
    "qpdf": _repository(
        "qpdf test files and fuzz regressions",
        "qpdf/qpdf",
        "534fa9a3c02378ea4725d9361dde16bf3d3d3d32",
        suffixes=(".pdf", ".fuzz"),
    ),
    "poppler-test": Dataset(
        description="poppler test repository",
        archives=(
            {
                "name": "test",
                "url": "https://gitlab.freedesktop.org/poppler/test/-/archive/0ef006dca68d2206387eca1d36ae06733812e387/test.tar.gz",
            },
        ),
    ),
    "fuzz-poppler": _oss_fuzz("poppler", "poppler_pdf_fuzzer", 231_224_223, "wE9pOh5Ss2WNSP3MGdeWuw=="),
    "fuzz-mupdf": _oss_fuzz("mupdf", "mupdf_pdf_fuzzer", 202_455_622, "gUUJxUWRcYPet71QwnPmhA=="),
    "fuzz-xpdf": _oss_fuzz("xpdf", "xpdf_fuzz_pdfload", 163_423_726, "kv3FZ3xT4qXfi7i8AyVlCQ=="),
    **{
        name: _oss_fuzz(project, fuzzer, size, md5)
        for name, project, fuzzer, size, md5 in (
            ("fuzz-poppler-file", "poppler", "poppler_pdf_file_fuzzer", 262_045_527, "a8znjJ9L83/V/d0zAtHhgQ=="),
            ("fuzz-poppler-draw", "poppler", "poppler_pdf_draw_fuzzer", 200_177_191, "TobAk+x+cjr52Nh0a26SQg=="),
            ("fuzz-poppler-qt", "poppler", "poppler_qt_pdf_fuzzer", 193_951_530, "4S7KCAG0DBvebe+TwQE+Sg=="),
            ("fuzz-poppler-annot", "poppler", "poppler_annot_fuzzer", 147_643_932, "fXLl7mixGfluLRjCyK1AoA=="),
            ("fuzz-poppler-label", "poppler", "poppler_page_label_fuzzer", 128_266_969, "RBzFkK+WXoll3uYUwu7DbQ=="),
            ("fuzz-poppler-doc", "poppler", "poppler_doc_fuzzer", 43_467_780, "obqAT1crTwcZDa28NGCiOQ=="),
            (
                "fuzz-pdfminer-page",
                "pdfminersix",
                "pdfminersix_page_extraction_fuzzer",
                8_582_632,
                "j5VWpc/jdNVGTjmcShYvtw==",
            ),
            (
                "fuzz-pdfminer-text",
                "pdfminersix",
                "pdfminersix_extract_text_fuzzer",
                5_884_665,
                "dkdgaQUUEnXkBQwfj0xFdA==",
            ),
        )
    },
    **{
        name: _repository(description, repository, commit)
        for name, description, repository, commit in (
            ("pdfcpu", "pdfcpu test files", "pdfcpu/pdfcpu", "a21a372de6864eccd9e554df63c7950dfd1a4b47"),
            ("pymupdf", "PyMuPDF test files", "pymupdf/PyMuPDF", "c220b70b22b45035dce6a5f3a3b36c055fca3f15"),
            ("pdfbox", "Apache PDFBox test files", "apache/pdfbox", "7822bedc4b93dfc661a376594c2a416434993e72"),
            ("pikepdf", "pikepdf test files", "pikepdf/pikepdf", "c0c4ceb713a2baa5beb040872198db83dafb3535"),
            (
                "pdfminer",
                "pdfminer.six test files",
                "pdfminer/pdfminer.six",
                "0bd92531dde2a51931503ddfacf26d8c529c0b63",
            ),
            (
                "py-pdf-samples",
                "py-pdf sample files",
                "py-pdf/sample-files",
                "80d67b91f3e28909756ca7807bbe8f43b599d12f",
            ),
            (
                "pdf20examples",
                "PDF Association PDF 2.0 examples",
                "pdf-association/pdf20examples",
                "c20f2c17bfcc4baab7cfe62e70fae64caf14d5fa",
            ),
        )
    },
}
