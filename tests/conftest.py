import shutil
import sys
from collections.abc import Callable
from pathlib import Path

import pdfs
import pytest

import pdfguard

DATA = Path(__file__).parent / "data"
# Where pdfguard._cap.MemoryCap has the OS refuse a worker memory past the limit, which sampling then only backs up.
MEMORY_CAPPED = sys.platform == "win32"
Pdfs = Callable[[str], Path]  # the `pdf` fixture's type
# Any worker holds more than 1 MiB: the first call after the document opens starts with a new worker, which opens it
# again. That one is kept, since another would hold as much.
NEW_WORKER_AFTER_OPENING = pdfguard.Limits(recycle_mib=1)


def pytest_runtest_setup(item: pytest.Item) -> None:
    if item.get_closest_marker("memory_capped") and not MEMORY_CAPPED:
        pytest.skip("the OS here does not cap a worker's memory: sampling alone holds it to the limit")
    if item.get_closest_marker("memory_sampled") and MEMORY_CAPPED:
        pytest.skip("the OS here caps a worker's memory, and would stop it before sampling could")


@pytest.fixture(scope="session")
def pdf(tmp_path_factory: pytest.TempPathFactory) -> Pdfs:
    """The path of a test PDF by name: one `pdfs` builds, written once a session."""
    directory = tmp_path_factory.mktemp("pdfs")

    def path(name: str) -> Path:
        file = directory / f"{name}.pdf"
        if not file.exists():
            file.write_bytes(getattr(pdfs, name)())
        return file

    return path


@pytest.fixture
def encrypted(tmp_path: Path) -> Path:
    """A PDF that opens only with a password."""
    return Path(shutil.copy(DATA / "encrypted.pdf", tmp_path))
