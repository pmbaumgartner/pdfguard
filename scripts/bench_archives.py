"""The archives a dataset's PDFs come from, as scripts/modal_bench.py handles them: fetched, gone through member by member,
and the PDFs among them packed, unparsed, into tar shards. Nothing here parses a PDF: a PDF is chosen by its name or its
first bytes, and stored by its SHA-256."""

import base64
import hashlib
import heapq
import math
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

MIB = 2**20
SHARD_FILES = 50
SHARD_BYTES = 100 * MIB
SOLO_BYTES = 50 * MIB  # a PDF larger has a shard of its own
LARGE_BYTES = 500 * MIB  # a PDF larger is read by run_large_shard


def extract(archive: tarfile.TarFile, member: tarfile.TarInfo) -> IO[bytes]:
    """The contents of a member that is a file."""
    data = archive.extractfile(member)
    if data is None:
        raise ValueError(f"{member.name} is not a file")
    return data


def store(source: Any, work: Path, cap: int = 8 * 2**30) -> tuple[str, int]:
    """Copy a member into `work`, named by its SHA-256 (one copy of each); its SHA-256 and size."""
    digest = hashlib.sha256()
    temporary = work / "incoming"
    size = 0
    with temporary.open("wb") as target:
        while chunk := source.read(MIB):
            digest.update(chunk)
            target.write(chunk)
            size += len(chunk)
            if size > cap:
                raise ValueError(f"a member is over {cap} bytes")
    sha = digest.hexdigest()
    final = work / f"{sha}.pdf"
    if final.exists():
        temporary.unlink()
    else:
        temporary.rename(final)
    return sha, size


def plan_shards(sizes: dict[str, int]) -> list[list[str]]:
    """Shards of at most SHARD_FILES PDFs and SHARD_BYTES each, the largest PDFs spread across them, and one of its
    own for each PDF over SOLO_BYTES."""
    shards = [[sha] for sha, size in sorted(sizes.items(), key=lambda each: -each[1]) if size > SOLO_BYTES]
    rest = sorted(((size, sha) for sha, size in sizes.items() if size <= SOLO_BYTES), reverse=True)
    if not rest:
        return shards
    count = max(math.ceil(len(rest) / SHARD_FILES), math.ceil(sum(size for size, _ in rest) / SHARD_BYTES))
    packed: list[list[str]] = [[] for _ in range(count)]
    open_shards = [(0, index) for index in range(count)]  # (bytes, index) of the shards with room for a PDF
    for size, sha in rest:
        while open_shards and len(packed[open_shards[0][1]]) >= SHARD_FILES:
            heapq.heappop(open_shards)
        if not open_shards or open_shards[0][0] + size > SHARD_BYTES:
            packed.append([])
            heapq.heappush(open_shards, (0, len(packed) - 1))
        total, index = heapq.heappop(open_shards)
        packed[index].append(sha)
        heapq.heappush(open_shards, (total + size, index))
    return shards + [shard for shard in packed if shard]


def pack(work: Path, sizes: dict[str, int], root: Path, prefix: str) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Write the PDFs in `work` to tar shards under `root`/shards/`prefix`; the shards, each with its path from
    `root`, and each PDF's shard. A PDF over SOLO_BYTES has a shard of its own, named solo_<its SHA-256's first 16
    digits>. A shard's kind is `large` if it holds one PDF over LARGE_BYTES, and `shard` otherwise."""
    target = root / "shards" / prefix
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    shards, shard_of = [], {}
    for number, shas in enumerate(plan_shards(sizes)):
        name = f"solo_{shas[0][:16]}" if len(shas) == 1 and sizes[shas[0]] > SOLO_BYTES else f"shard_{number:04d}"
        path = target / f"{name}.tar"
        with tarfile.open(path, "w") as archive:
            for sha in shas:
                archive.add(work / f"{sha}.pdf", arcname=f"{sha}.pdf")
        total = sum(sizes[sha] for sha in shas)
        kind = "large" if len(shas) == 1 and total > LARGE_BYTES else "shard"
        shard_id = f"{prefix}/{name}"
        shards.append({"id": shard_id, "path": str(path.relative_to(root)), "kind": kind, "bytes": total, "shas": shas})
        shard_of.update(dict.fromkeys(shas, shard_id))
    return shards, shard_of


class Prefixed:
    """A file whose first bytes, already read, are `head`."""

    def __init__(self, head: bytes, rest: Any) -> None:
        self.head, self.rest = head, rest

    def read(self, size: int = -1) -> bytes:
        if self.head:
            data, self.head = self.head, b""
            return data
        return self.rest.read(size)


def download(archive: dict[str, Any], path: Path) -> dict[str, Any]:
    """Download an archive to `path`, checked against the size, MD5 and SHA-512 it is pinned to, if any; what was
    fetched."""
    url = archive["url"]
    digests = {name: hashlib.new(name) for name in ("md5", "sha256", "sha512")}
    size = 0
    began = time.monotonic()
    with urllib.request.urlopen(url, timeout=300) as response, path.open("wb") as target:
        served = {"etag": response.headers.get("ETag"), "last_modified": response.headers.get("Last-Modified")}
        while chunk := response.read(16 * MIB):
            for digest in digests.values():
                digest.update(chunk)
            size += len(chunk)
            target.write(chunk)
    if "bytes" in archive and size != archive["bytes"]:
        raise ValueError(f"{url}: read {size} bytes of {archive['bytes']}")
    if "md5" in archive and base64.b64encode(digests["md5"].digest()).decode() != archive["md5"]:
        raise ValueError(f"{url}: MD5 is not the pinned {archive['md5']}")
    if "sha512" in archive and (sha512 := digests["sha512"].hexdigest()) != archive["sha512"]:
        raise ValueError(f"{url}: SHA-512 {sha512} is not the pinned {archive['sha512']}")
    return {
        "url": url,
        "bytes": size,
        "sha256": digests["sha256"].hexdigest(),
        **served,
        "download_seconds": round(time.monotonic() - began, 1),
    }


def archive_members(path: Path, work: Path, templates: bool) -> Iterator[tuple[str, Any]]:
    """Each file of the ZIP or tar at `path`, as its name and a readable; with `templates`, PDFium's testing/
    directory, and each of its .in templates made into a PDF by its own fixup_pdf_template.py, under the template's
    name."""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as bundle:
            for info in bundle.infolist():
                if not info.is_dir():
                    with bundle.open(info) as data:
                        yield info.filename, data
        return
    if not templates:
        with tarfile.open(path) as archive:
            for member in archive:
                if member.isfile():
                    with extract(archive, member) as data:
                        yield member.name.removeprefix("./"), data
        return
    tree, made = work / "testing", work / "made"
    with tarfile.open(path) as archive:
        archive.extractall(tree, filter="data")
    fixup = tree / "tools" / "fixup_pdf_template.py"
    for template in sorted(tree.rglob("*.in")):
        target = made / template.relative_to(tree).parent
        target.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [sys.executable, "-I", str(fixup), f"--output-dir={target}", str(template)],
            capture_output=True,
            check=False,
        )
        output = target / f"{template.stem}.pdf"
        if output.exists():
            with output.open("rb") as data:
                yield f"testing/{template.relative_to(tree)}", data
    for pdf in sorted(tree.rglob("*")):
        if pdf.is_file() and pdf.suffix.lower() == ".pdf":
            with pdf.open("rb") as data:
                yield f"testing/{pdf.relative_to(tree)}", data
