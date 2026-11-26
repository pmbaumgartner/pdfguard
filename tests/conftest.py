import shutil
from collections.abc import Callable
from pathlib import Path

import pdfs
import pytest

DATA = Path(__file__).parent / "data"


@pytest.fixture(scope="session")
def pdf(tmp_path_factory: pytest.TempPathFactory) -> Callable[[str], Path]:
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
