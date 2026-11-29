"""Stress pdfguard on Modal: read every page of every PDF of public corpora of broken, hostile and unusual PDFs,
and check that pdfguard keeps its guarantees. No PDF is ever downloaded to the machine that runs this script. See
scripts/README.md for what each stage reads and how to run it.

    uv run --group bench modal run scripts/modal_bench.py::canary
    uv run --group bench modal run --detach scripts/modal_bench.py::ingest_stage1
    uv run --group bench modal run scripts/modal_bench.py::bench --run-id stage1-smoke --stage stage1 --max-shards 5
    uv run --group bench modal run --detach scripts/modal_bench.py::bench --run-id stage1 --stage stage1
    uv run --group bench modal run scripts/modal_bench.py::report --run-id stage1

Ingestion streams each archive into a container and packs its PDFs, unparsed, into tar shards on the
`pdfguard-corpora` Volume. An archive the Volume already holds is not fetched again, so running a stage's ingest
again only fills in what is missing. From UNSAFE-DOCS' ZIPs only the members wanted are fetched, by byte range. The
hard set (`hard_set`) is every PDF any run so far lost a worker on, or broke an invariant with, read from the shards
the Volume holds it in.

A benchmark's coordinator hands the shards to locked-down workers (no network, no access to Modal, the corpus mounted
read-only), which read every page of every PDF with scripts/modal_soak_core.py and return a row for each. The
coordinator writes them to the `pdfguard-results` Volume as they come, so a run resumes where it stopped. A shard
whose container is lost is read again one PDF at a time, each in a container of its own, to find the PDF that lost it.

Every run is held to a spending budget: the coordinator stops handing out shards once its estimate of what the
workers have cost passes `--budget-usd`, or once the Workspace's metered cost for the month passes `--cycle-cap-usd`.
"""

import asyncio
import base64
import hashlib
import heapq
import io
import json
import math
import os
import platform
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree
import zipfile
import zlib
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import IO, Any, override

import modal

ROOT = Path(__file__).resolve().parent.parent
CORPORA = Path("/corpora")
RESULTS = Path("/results")
MIB = 2**20
SHARD_FILES = 50
SHARD_BYTES = 100 * MIB
SOLO_BYTES = 50 * MIB  # a PDF larger has a shard of its own
LARGE_BYTES = 500 * MIB  # a PDF larger is read by run_large_shard
# What Modal charges on the Starter plan, from `modal billing rates`, in dollars an hour. A container is charged for
# the larger of what it requests and what it uses.
CPU_RATE = 0.0473  # a core
MEMORY_RATE = 0.008  # a GiB
OVERHEAD = 1.3  # what containers use past their request, and their start and idle time, on top of the calls' time

STRESSFUL_URL = "https://labs.pdfa.org/stressful-corpus/pdfs_202011/{batch}.tgz"
STRESSFUL_BATCHES = tuple(f"batch{number}" for number in range(1, 7))
# Each batch's SHA-512.
STRESSFUL_SHA512 = {
    "batch1": "8163368737a65febcf95ecba68ba5e05fd0487b1b234a1a36f438d7e6314756e2e0433f33eb0556768e1a45948d585abaa49ade350a1de728e89fc581f5fcde1",
    "batch2": "d96c5e20f4e1d86ab69feb5cd5fc0f651e28eb21ff04f4918e0ff09abbadfd842905240345d77c949d31cb307b3567ad4cf307f5c80688ee90287c69adcdb141",
    "batch3": "a00bbb1e97f101db7686d73c43d3f85f4cdf226bc0ffa84462fc309202bfa7a5fd600c6e2c1a77f9244bed8f7209e548cd9a29cb681919b05a6ebf34c15cbd1b",
    "batch4": "19479a17b5a7171a76274ada7ddd75a065c972e77c08c0b9b3519a109d64664372bf3f3269e3623f4016af3a5f8f5f68efcd36783f5332b234fefc1a6783a9ab",
    "batch5": "f5650ee02b1173139f5a8e3385aa140e2a6a68fcf0c35b8211ed62825b141de2d34e70ee865dddab36cca21e2eae841bb686729dcfa1bf6dc17b706b37b99c16",
    "batch6": "bc90ca4ab204b8ea40001f9c7a0dcbedf201f5164131e688f2fa4938ba12e88adbc7183ca01de3c2f44700a1275195bc8d1916e2c956076ed140a70c70d3306c",
}
BUCKET = "https://digitalcorpora.s3.amazonaws.com/"
UNSAFE_PREFIX = "corpora/files/CC-MAIN-2021-31-UNSAFE/corpora-pdf/"
UNSAFE_SETS = ("common-crawl-cmin", "govdocs-cmin")  # directories under corpora-pdf/ in the ZIPs

# Stage 2b: every .pdf member of 4 of Govdocs1's 1,000 ZIPs and of 4 of SafeDocs' 7,933 untruncated Common Crawl ZIPs,
# drawn with random.Random(20261128).sample(range(1000), 4), then .sample(range(7933), 4) on the sorted S3 listing.
STAGE2B_ARCHIVES = (
    ("govdocs1", "corpora/files/govdocs1/zipfiles/117.zip", 339_068_746),
    ("govdocs1", "corpora/files/govdocs1/zipfiles/471.zip", 289_307_443),
    ("govdocs1", "corpora/files/govdocs1/zipfiles/751.zip", 312_195_412),
    ("govdocs1", "corpora/files/govdocs1/zipfiles/906.zip", 278_962_255),
    ("safedocs", "corpora/files/CC-MAIN-2021-31-PDF-UNTRUNCATED/zipfiles/0000-0999/0117.zip", 1_623_436_296),
    ("safedocs", "corpora/files/CC-MAIN-2021-31-PDF-UNTRUNCATED/zipfiles/0000-0999/0781.zip", 1_211_993_967),
    ("safedocs", "corpora/files/CC-MAIN-2021-31-PDF-UNTRUNCATED/zipfiles/5000-5999/5240.zip", 1_171_457_358),
    ("safedocs", "corpora/files/CC-MAIN-2021-31-PDF-UNTRUNCATED/zipfiles/6000-6999/6391.zip", 1_500_226_407),
)
# Stage 3: PDF readers' own test files and fuzzing corpora, each pinned to a commit or, for the OSS-Fuzz corpora, to
# its size and MD5. ClusterFuzz uploads each corpus again every day, under a new generation that the last one's does not
# outlive, mostly with the same bytes: the pin is to the bytes, and fails once they change. PDFium's own fuzzing corpus is not public; its
# testing/ directory has its regression PDFs and the .in templates its fixup_pdf_template.py makes into more.
_OSS_FUZZ = "https://storage.googleapis.com/{}-backup.clusterfuzz-external.appspot.com/corpus/libFuzzer/{}/public.zip"
STAGE3_SOURCES = (
    {
        "corpus": "pdfium",
        "url": "https://pdfium.googlesource.com/pdfium/+archive/31e80351ba22dc50160116aad33e2e5b329b2658/testing.tar.gz",
        "templates": True,
    },
    {
        "corpus": "verapdf",
        "url": "https://codeload.github.com/veraPDF/veraPDF-corpus/tar.gz/bb75f4f0073d9350dfd058c0162a367e6fadf25e",
    },
    {
        "corpus": "pdfjs",
        "url": "https://codeload.github.com/mozilla/pdf.js/tar.gz/9548d30dd48ac1e23cc4bd7267d987d58d3cda28",
    },
    {
        "corpus": "qpdf",
        "url": "https://codeload.github.com/qpdf/qpdf/tar.gz/534fa9a3c02378ea4725d9361dde16bf3d3d3d32",
        "suffixes": (".pdf", ".fuzz"),  # fuzz/qpdf_extra/*.fuzz are inputs OSS-Fuzz found
    },
    {
        "corpus": "poppler-test",
        "url": "https://gitlab.freedesktop.org/poppler/test/-/archive/0ef006dca68d2206387eca1d36ae06733812e387/test.tar.gz",
    },
    {
        "corpus": "fuzz-poppler",
        "url": _OSS_FUZZ.format("poppler", "poppler_pdf_fuzzer"),
        "bytes": 231_224_223,
        "md5": "wE9pOh5Ss2WNSP3MGdeWuw==",
        "suffixes": None,
    },
    {
        "corpus": "fuzz-mupdf",
        "url": _OSS_FUZZ.format("mupdf", "mupdf_pdf_fuzzer"),
        "bytes": 202_455_622,
        "md5": "gUUJxUWRcYPet71QwnPmhA==",
        "suffixes": None,
    },
    {
        "corpus": "fuzz-xpdf",
        "url": _OSS_FUZZ.format("xpdf", "xpdf_fuzz_pdfload"),
        "bytes": 163_423_726,
        "md5": "kv3FZ3xT4qXfi7i8AyVlCQ==",
        "suffixes": None,
    },
)
# Stage 4: the rest of UNSAFE-DOCS (the SafeDocs program's evaluation and hackathon sets: these in full, and 10 of
# the ZIPs holding each sampled set, drawn with random.Random(20261128).sample(keys, 10) from their sorted keys, one
# set after the other), more whole-PDF OSS-Fuzz corpora, and more PDF readers' own test files.
STAGE4_UNSAFE_SETS = (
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
STAGE4_UNSAFE_SAMPLED = {  # set: the corpora-pdf-<name>.zip it is read from
    "evalThree": ("x048", "x131", "x151", "x402", "x433", "x437", "x505", "x595", "x689", "x747"),
    "hackathonTwo": ("x758-03", "x760-03", "x783", "x794", "x826", "x858", "x861", "x899", "x925", "x961"),
}
STAGE4_SOURCES = (
    *(
        {"corpus": corpus, "url": _OSS_FUZZ.format(project, fuzzer), "bytes": size, "md5": md5, "suffixes": None}
        for corpus, project, fuzzer, size, md5 in (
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
    ),
    {
        "corpus": "pdfium-tests",  # PDFium's testing/corpus, its pixel tests' PDFs, at the revision its DEPS pins
        "url": "https://pdfium.googlesource.com/pdfium_tests/+archive/2bcc4fdc9abe4c4c115c82c486ac4c46f1d474c5.tar.gz",
    },
    *(
        {"corpus": corpus, "url": f"https://codeload.github.com/{repository}/tar.gz/{commit}"}
        for corpus, repository, commit in (
            ("pdfcpu", "pdfcpu/pdfcpu", "a21a372de6864eccd9e554df63c7950dfd1a4b47"),
            ("pymupdf", "pymupdf/PyMuPDF", "c220b70b22b45035dce6a5f3a3b36c055fca3f15"),
            ("pdfbox", "apache/pdfbox", "7822bedc4b93dfc661a376594c2a416434993e72"),
            ("pikepdf", "pikepdf/pikepdf", "c0c4ceb713a2baa5beb040872198db83dafb3535"),
            ("pdfminer", "pdfminer/pdfminer.six", "0bd92531dde2a51931503ddfacf26d8c529c0b63"),
            ("py-pdf-samples", "py-pdf/sample-files", "80d67b91f3e28909756ca7807bbe8f43b599d12f"),
            ("pdf20examples", "pdf-association/pdf20examples", "c20f2c17bfcc4baab7cfe62e70fae64caf14d5fa"),
        )
    ),
)
# What a stage leaves out because an earlier stage read it.
EARLIER_STAGES = {
    "stage1": (),
    "stage2": ("stage1",),
    "stage2b": ("stage1", "stage2"),
    "stage3": ("stage1", "stage2", "stage2b"),
    "stage4": ("stage1", "stage2", "stage2b", "stage3"),
}
LOST = ("TimedOut", "MemoryExceeded", "Crashed")

DEFAULT_CONFIG = {
    "timeout_s": 10.0,
    "memory_mib": 1024,
    "long_edge": 512,
    "fallback_long_edge": 256,
    "give_up_after": 20,
    "outline_limit": 10_000,
    "outline_budget_s": 30.0,
    "doc_budget_s": 900.0,  # in run_shard
    "long_doc_budget_s": 3000.0,  # in run_large_shard and run_isolated_pdf
    "spare_workers": 0,
}

app = modal.App("pdfguard-stress")
corpora = modal.Volume.from_name("pdfguard-corpora", create_if_missing=True, version=2)
results = modal.Volume.from_name("pdfguard-results", create_if_missing=True, version=2)

fetch_image = modal.Image.debian_slim(python_version="3.13")
_pdfguard_image = (
    modal.Image.debian_slim(python_version="3.13")
    .apt_install("fonts-dejavu-core", "fonts-liberation")
    .uv_pip_install("pypdfium2>=5.14,<6", "psutil>=7")
    .add_local_file(ROOT / "pyproject.toml", "/src/pyproject.toml", copy=True)
    .add_local_file(ROOT / "README.md", "/src/README.md", copy=True)
    .add_local_dir(ROOT / "src", "/src/src", copy=True, ignore=["**/__pycache__"])
    # Installed, so that `python -P -m pdfguard._worker` finds it wherever it starts.
    .run_commands("pip install --no-deps /src")
)
bench_image = _pdfguard_image.add_local_file(ROOT / "scripts" / "modal_soak_core.py", "/root/modal_soak_core.py")
canary_image = (
    _pdfguard_image.uv_pip_install("pytest>=9.2.0", "pillow>=13.0.0", "numpy>=2.5.5")
    .add_local_dir(ROOT / "tests", "/src/tests", ignore=["**/__pycache__"])
    .add_local_file(ROOT / "scripts" / "modal_soak_core.py", "/root/modal_soak_core.py")
)

# The functions that read PDFs: nothing they could reach is worth having.
_LOCKED_DOWN: dict[str, Any] = {
    "image": bench_image,
    "volumes": {str(CORPORA): corpora.with_mount_options(read_only=True)},
    "cpu": (1.0, 2.0),
    "memory": (2048, 4096),  # one worker of memory_mib=1024 and room for its spikes between two samples
    "retries": 0,
    "block_network": True,
    "restrict_modal_access": True,
    "scaledown_window": 10,
}
_WORKER_RATE = (1.0 * CPU_RATE + 2.0 * MEMORY_RATE) / 3600  # dollars a second, at the request


# Reading shards.


def _run_task(task: dict[str, Any], config: dict[str, Any], timeout_s: float, doc_budget_s: float) -> dict[str, Any]:
    """Read every PDF of the task's shard that the task names; stop starting new ones in time to return within
    `timeout_s`, and hand back the rest."""
    import modal_soak_core as core

    import pdfguard

    began = time.monotonic()
    values: dict[str, Any] = {key: config[key] for key in core.Config.__dataclass_fields__ if key in config}
    values["doc_budget_s"] = doc_budget_s
    settings = core.Config(**values)
    last_start = timeout_s - doc_budget_s - 120  # the latest a document may start and still finish in time
    work = Path(tempfile.mkdtemp(prefix="shard-"))
    rows: list[dict[str, Any]] = []
    leftovers: list[dict[str, Any]] = []
    memory = core.Memory()
    pdfguard.set_spare_workers(settings.spare_workers)
    try:
        with tarfile.open(CORPORA / task["path"]) as archive:
            for position, entry in enumerate(task["members"]):
                if time.monotonic() - began > last_start:
                    leftovers = task["members"][position:]
                    break
                member = archive.getmember(f"{entry['sha256']}.pdf")
                path = work / member.name  # named by its SHA-256 at ingestion: nothing to escape /tmp with
                with _extract(archive, member) as source, path.open("wb") as target:
                    shutil.copyfileobj(source, target, 16 * MIB)
                try:
                    rows.append({**entry, **core.soak_document(path, settings)})
                finally:
                    path.unlink(missing_ok=True)
                memory.sample()
    finally:
        pdfguard.set_spare_workers(0)
        shutil.rmtree(work, ignore_errors=True)
    invariants = []
    if memory.drifted():
        invariants.append({"name": "caller_rss_drift", "memory_mib": memory.mib()})
    if (left := core.workers()) != 0:
        invariants.append({"name": "leaked_workers", "count": left, "where": "end of shard"})
    return {
        "seconds": round(time.monotonic() - began, 2),
        "memory_mib": memory.mib(),
        "invariants": invariants,
        "leftovers": leftovers,
        "env": _environment(),
        "rows": rows,
    }


def _environment() -> dict[str, Any]:
    shm = os.statvfs("/dev/shm")
    try:
        oom_score_adj = Path("/proc/self/oom_score_adj").read_text().strip()
    except OSError as error:
        oom_score_adj = repr(error)
    return {
        "cpus": os.cpu_count(),
        "affinity": len(os.sched_getaffinity(0)),
        "shm_mib": shm.f_frsize * shm.f_blocks // MIB,
        "kernel": platform.release(),
        "proc_version": Path("/proc/version").read_text().strip()[:200],
        "python": platform.python_version(),
        "oom_score_adj": oom_score_adj,
    }


@app.function(**_LOCKED_DOWN, timeout=1800, max_containers=60)
def run_shard(task: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    return _run_task(task, config, 1800, config["doc_budget_s"])


# No ephemeral_disk: Modal's least is 512 GiB, which it bills as 25.6 GiB of memory, and is already every
# container's quota.
@app.function(**_LOCKED_DOWN, timeout=3600, max_containers=4)
def run_large_shard(task: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    return _run_task(task, config, 3600, config["long_doc_budget_s"])


@app.function(**_LOCKED_DOWN, timeout=3600, max_containers=60, single_use_containers=True)
def run_isolated_pdf(task: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """A task in a container of its own: one PDF of a shard whose container was lost, or, with
    `--single-use-containers`, every shard."""
    return _run_task(task, config, 3600, config["long_doc_budget_s"])


# The coordinator.


def _task_key(task_id: str) -> str:
    return task_id.replace("/", "__").replace("#", "--")


def _load_tasks(stage: str, max_shards: int) -> list[dict[str, Any]]:
    with (CORPORA / "manifests" / stage / "shards.jsonl").open() as lines:
        tasks = [json.loads(line) for line in lines]
    tasks.sort(key=lambda task: -task["bytes"])  # the largest first, so that none is left to finish alone
    if max_shards:
        canaries = [task for task in tasks if task["id"].startswith("canaries/")]
        normal = [task for task in tasks if task["kind"] == "shard" and task not in canaries]
        step = max(1, len(normal) // max(1, max_shards - len(canaries)))
        tasks = (canaries + normal[::step])[:max_shards]
    return tasks


def _billed_so_far() -> float | None:
    """The Workspace's metered cost this month, before credits; None where it cannot be read."""
    try:
        return float(modal.Workspace.from_context().billing.summary().metered_cost)
    except Exception as error:
        print(f"billing summary unavailable: {type(error).__name__}: {error}", flush=True)
        return None


@app.function(
    image=bench_image,
    volumes={str(CORPORA): corpora.with_mount_options(read_only=True), str(RESULTS): results},
    cpu=0.25,
    memory=1024,
    timeout=21600,
)
async def run_benchmark(
    run_id: str,
    stage: str,
    config: dict[str, Any],
    max_shards: int = 0,
    budget_usd: float = 10.0,
    cycle_cap_usd: float = 25.0,
    single_use: bool = False,
    concurrency: int = 60,
    max_isolated: int = 300,
) -> dict[str, Any]:
    import modal_soak_core as core

    run_dir = RESULTS / "runs" / run_id
    done_dir = run_dir / "shards"
    done_dir.mkdir(parents=True, exist_ok=True)
    config_path = run_dir / "config.json"
    settings = {"stage": stage, "config": config, "max_shards": max_shards, "single_use": single_use}
    if config_path.exists() and json.loads(config_path.read_text()) != settings:
        raise ValueError(f"run {run_id} was started with other settings: {config_path.read_text()}")
    config_path.write_text(json.dumps(settings, indent=1))

    tasks = _load_tasks(stage, max_shards)
    pending_dir = run_dir / "pending"  # tasks made during the run, kept until done so that a resumed run has them
    pending_dir.mkdir(exist_ok=True)
    tasks += [json.loads(path.read_text()) for path in sorted(pending_dir.glob("*.json"))]
    done = {path.stem for path in done_dir.glob("*.json")}
    spent = sum(json.loads(path.read_text()).get("cost_usd", 0.0) for path in done_dir.glob("*.json"))
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    for task in tasks:
        if _task_key(task["id"]) not in done:
            queue.put_nowait(task)
    print(f"{run_id}: {len(tasks)} tasks, {len(done)} done before, ${spent:.2f} spent before", flush=True)
    state: dict[str, Any] = {
        "spent": spent,
        "stopped": None,
        "lost": [],
        "isolated": 0,
        "finished": 0,
        "began": time.monotonic(),
    }
    last_billing_check = 0.0

    def schedule(task: dict[str, Any]) -> None:
        (pending_dir / f"{_task_key(task['id'])}.json").write_text(json.dumps(task))
        queue.put_nowait(task)

    def save(task: dict[str, Any], record: dict[str, Any]) -> None:
        key = _task_key(task["id"])
        path = done_dir / f"{key}.json"
        temporary = path.with_suffix(".partial")
        temporary.write_text(json.dumps({"task": task["id"], "kind": task["kind"], **record}))
        temporary.rename(path)
        (pending_dir / f"{key}.json").unlink(missing_ok=True)

    def function_for(task: dict[str, Any]) -> modal.Function:
        if task["kind"] == "isolated" or single_use:
            return run_isolated_pdf
        return run_large_shard if task["kind"] == "large" else run_shard

    def lose(task: dict[str, Any], message: str) -> None:
        """A task whose container was lost: read each of its PDFs again, alone in a container, to find the one
        that lost it; past `max_isolated` of them, or for one PDF already alone, record the loss."""
        if task["kind"] == "isolated":
            rows = [{**task["members"][0], "doc_status": "container_failure", "container_error": message}]
            rows[0]["isolated"] = True
            save(task, {"error": message, "cost_usd": 0.0, "rows": rows})
            return
        state["lost"].append(task["id"])
        room = max(0, max_isolated - state["isolated"])
        alone, rest = task["members"][:room], task["members"][room:]
        state["isolated"] += len(alone)
        for entry in alone:
            schedule({**task, "id": f"{task['id']}#{entry['sha256'][:16]}", "kind": "isolated", "members": [entry]})
        rows = [{**entry, "doc_status": "container_failure", "container_error": message} for entry in rest]
        save(task, {"error": message, "cost_usd": 0.0, "isolated_members": len(alone), "rows": rows})
        if len(state["lost"]) > 20 and not state["stopped"]:
            state["stopped"] = f"{len(state['lost'])} shards lost their containers: something is wrong beyond a PDF"

    async def worker() -> None:
        nonlocal last_billing_check
        while True:
            task = await queue.get()
            try:
                if state["stopped"]:
                    continue
                began = time.monotonic()
                try:
                    result = await function_for(task).remote.aio(task, config)
                except Exception as error:
                    seconds = time.monotonic() - began
                    state["spent"] += seconds * _WORKER_RATE * OVERHEAD
                    message = f"{type(error).__name__}: {error}"[:2000]
                    print(f"task {task['id']} lost its container after {seconds:.0f}s: {message}", flush=True)
                    lose(task, message)
                    continue
                cost = result["seconds"] * _WORKER_RATE * OVERHEAD
                state["spent"] += cost
                if task["kind"] == "isolated":
                    for row in result["rows"]:
                        row["isolated"] = True
                for number, chunk in enumerate(_chunks(result.pop("leftovers"), SHARD_FILES), 1):
                    schedule({**task, "id": f"{task['id']}+{number}", "members": chunk})
                save(task, {"cost_usd": cost, **result})
                state["finished"] += 1
                if state["finished"] % 25 == 0:
                    elapsed = time.monotonic() - state["began"]
                    print(f"{state['finished']} tasks in {elapsed:.0f}s, about ${state['spent']:.2f}", flush=True)
                if state["spent"] > budget_usd and not state["stopped"]:
                    state["stopped"] = f"estimated cost ${state['spent']:.2f} passed the budget of ${budget_usd:.2f}"
                if time.monotonic() - last_billing_check > 300:
                    last_billing_check = time.monotonic()
                    billed = await asyncio.to_thread(_billed_so_far)
                    if billed is not None and billed > cycle_cap_usd and not state["stopped"]:
                        state["stopped"] = f"this month's metered cost ${billed:.2f} passed ${cycle_cap_usd:.2f}"
            finally:
                queue.task_done()

    workers = [asyncio.create_task(worker()) for _ in range(concurrency)]
    await queue.join()
    for each in workers:
        each.cancel()
    if stopped := state.get("stopped"):
        print(f"stopped: {stopped}", flush=True)
    summary = _summarize_run(run_dir, core)
    summary["run"] = {
        "run_id": run_id,
        "settings": settings,
        "tasks": len(tasks),
        "lost_shards": state["lost"],
        "isolated_pdfs": state["isolated"],
        "stopped": state["stopped"],
        "estimated_cost_usd": round(state["spent"], 2),
        "wall_seconds": round(time.monotonic() - state["began"], 1),
    }
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=1))
    await results.commit.aio()
    return summary


def _chunks(items: list[Any], size: int) -> Iterable[list[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _summarize_run(run_dir: Path, core: Any) -> dict[str, Any]:
    """Summarize every task the run has finished, and write its violations, one JSON object a line."""
    rows, shard_violations, env, worker_seconds, cost = [], [], {}, 0.0, 0.0
    for path in sorted((run_dir / "shards").glob("*.json")):
        record = json.loads(path.read_text())
        rows.extend(record["rows"])
        shard_violations.extend({"task": record["task"], **each} for each in record.get("invariants", ()))
        env = record.get("env") or env
        worker_seconds += record.get("seconds", 0.0)
        cost += record.get("cost_usd", 0.0)
    found = core.violations(rows) + shard_violations
    with (run_dir / "violations.jsonl").open("w") as lines:
        lines.writelines(json.dumps(each) + "\n" for each in found)
    summary = core.summarize(rows)
    summary["shard_invariants"] = len(shard_violations)
    summary["worker_seconds"] = round(worker_seconds, 1)
    summary["estimated_worker_cost_usd"] = round(cost, 2)
    summary["environment"] = env
    return summary


@app.function(
    image=bench_image,
    volumes={str(CORPORA): corpora.with_mount_options(read_only=True), str(RESULTS): results},
    cpu=0.25,
    memory=2048,
    timeout=1800,
)
def summarize_run(run_id: str) -> dict[str, Any]:
    """Summarize a run again from what it has finished, as `run_benchmark` does when it ends."""
    import modal_soak_core as core

    run_dir = RESULTS / "runs" / run_id
    summary = _summarize_run(run_dir, core)
    previous = run_dir / "summary.json"
    if previous.exists():
        summary["run"] = json.loads(previous.read_text()).get("run")
    previous.write_text(json.dumps(summary, indent=1))
    results.commit()
    return summary


# Ingestion. Nothing here parses a PDF: a PDF is chosen by its name or its first bytes, and stored by its SHA-256.


def _extract(archive: tarfile.TarFile, member: tarfile.TarInfo) -> IO[bytes]:
    """The contents of a member that is a file."""
    data = archive.extractfile(member)
    if data is None:
        raise ValueError(f"{member.name} is not a file")
    return data


class _Hashing(io.RawIOBase):
    """A file whose reads also go into `digest` and are counted."""

    def __init__(self, raw: Any, digest: Any) -> None:
        super().__init__()
        self.raw, self.digest, self.count = raw, digest, 0

    @override
    def readable(self) -> bool:
        return True

    @override
    def read(self, size: int = -1) -> bytes:
        data = self.raw.read(size)
        self.digest.update(data)
        self.count += len(data)
        return data


def _store(source: Any, work: Path, cap: int = 8 * 2**30) -> tuple[str, int, bool]:
    """Copy a member into `work`, named by its SHA-256 (one copy of each); its SHA-256, size and whether it
    starts with %PDF."""
    digest = hashlib.sha256()
    temporary = work / "incoming"
    size = 0
    head = b""
    with temporary.open("wb") as target:
        while chunk := source.read(MIB):
            if not head:
                head = chunk[:5]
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
    return sha, size, head.startswith(b"%PDF")


def _plan_shards(sizes: dict[str, int]) -> list[list[str]]:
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


def _pack(work: Path, sizes: dict[str, int], prefix: str) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Write the PDFs in `work` to tar shards under CORPORA/shards/`prefix`; the shards, and each PDF's shard."""
    target = CORPORA / "shards" / prefix
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    shards, shard_of = [], {}
    for number, shas in enumerate(_plan_shards(sizes)):
        name = f"solo_{shas[0][:16]}" if len(shas) == 1 and sizes[shas[0]] > SOLO_BYTES else f"shard_{number:04d}"
        path = target / f"{name}.tar"
        with tarfile.open(path, "w") as archive:
            for sha in shas:
                archive.add(work / f"{sha}.pdf", arcname=f"{sha}.pdf")
        total = sum(sizes[sha] for sha in shas)
        kind = "large" if len(shas) == 1 and total > LARGE_BYTES else "shard"
        shard_id = f"{prefix}/{name}"
        shards.append(
            {"id": shard_id, "path": str(path.relative_to(CORPORA)), "kind": kind, "bytes": total, "shas": shas}
        )
        shard_of.update(dict.fromkeys(shas, shard_id))
    return shards, shard_of


def _write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as lines:
        lines.writelines(json.dumps(row) + "\n" for row in rows)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open() as lines:
        return [json.loads(line) for line in lines]


@app.function(image=fetch_image, volumes={str(CORPORA): corpora}, cpu=(1.0, 2.0), memory=2048, timeout=14400, retries=1)
def ingest_stressful_batch(batch: str) -> dict[str, Any]:
    """Stream one batch of the Stressful PDF Corpus and shard every file named .pdf or starting with %PDF; a batch
    already held is left as it is."""
    url = STRESSFUL_URL.format(batch=batch)
    corpora.reload()
    if (CORPORA / "manifests" / "stage1" / f"sources-{batch}.json").exists():
        return {"batch": batch, "held": True}
    work = Path(tempfile.mkdtemp(prefix=f"{batch}-"))
    entries, sizes = [], {}
    sha512 = hashlib.sha512()
    began = time.monotonic()
    with urllib.request.urlopen(url, timeout=300) as response:
        length = int(response.headers["Content-Length"])
        source = {"url": url, "bytes": length, "etag": response.headers.get("ETag")}
        source["last_modified"] = response.headers.get("Last-Modified")
        stream = _Hashing(response, sha512)
        with tarfile.open(fileobj=stream, mode="r|gz") as archive:
            for member in archive:
                if not member.isfile():
                    continue
                name = member.name.removeprefix("./")
                with _extract(archive, member) as data:
                    head = data.read(5)
                    if not (name.lower().endswith(".pdf") or head.startswith(b"%PDF")):
                        continue
                    sha, size, pdf_header = _store(_Prefixed(head, data), work)
                parts = name.split("/")
                parts = parts[1:] if parts[0] == batch and len(parts) > 1 else parts
                category = parts[0] if len(parts) > 1 else "(none)"
                entries.append(
                    {
                        "corpus": "stressful",
                        "batch": batch,
                        "category": category,
                        "member": name,
                        "sha256": sha,
                        "bytes": size,
                        "pdf_header": pdf_header,
                    }
                )
                sizes[sha] = size
    if stream.count != length:
        raise ValueError(f"{url}: read {stream.count} bytes of {length}")
    source["sha512"] = sha512.hexdigest()
    if source["sha512"] != STRESSFUL_SHA512[batch]:
        raise ValueError(f"{url}: SHA-512 {source['sha512']} is not the pinned {STRESSFUL_SHA512[batch]}")
    source["download_seconds"] = round(time.monotonic() - began, 1)
    shards, shard_of = _pack(work, sizes, f"stage1/stressful/{batch}")
    shutil.rmtree(work, ignore_errors=True)
    for entry in entries:
        entry["shard"] = shard_of[entry["sha256"]]
    manifests = CORPORA / "manifests" / "stage1"
    _write_jsonl(manifests / f"stressful-{batch}.jsonl", entries)
    _write_jsonl(manifests / f"shards-{batch}.jsonl", shards)
    (manifests / f"sources-{batch}.json").write_text(json.dumps(source, indent=1))
    corpora.commit()
    return {"batch": batch, "files": len(entries), "unique": len(sizes), "shards": len(shards), **source}


class _Prefixed:
    """A file whose first bytes, already read, are `head`."""

    def __init__(self, head: bytes, rest: Any) -> None:
        self.head, self.rest = head, rest

    def read(self, size: int = -1) -> bytes:
        if self.head:
            data, self.head = self.head, b""
            return data
        return self.rest.read(size)


def _canary_pdfs() -> list[tuple[dict[str, Any], bytes]]:
    sys.path.insert(0, "/src/tests")
    import pdfs  # ty: ignore[import-not-found]  # tests/, found on the path above in the container

    out = []
    for name in ("report", "wordy", "lengthy", "drawing", "form", "ribbon", "poster", "explosive", "gallery"):
        meta = {"corpus": "canaries", "batch": "tests", "category": name, "member": f"tests/pdfs.py::{name}"}
        out.append((meta, getattr(pdfs, name)()))
    return out


@app.function(image=canary_image, volumes={str(CORPORA): corpora}, timeout=600)
def build_canaries() -> dict[str, Any]:
    """Write the canary shard: the PDFs tests/pdfs.py builds."""
    work = Path(tempfile.mkdtemp(prefix="canaries-"))
    entries, sizes = [], {}
    for meta, data in _canary_pdfs():
        sha = hashlib.sha256(data).hexdigest()
        (work / f"{sha}.pdf").write_bytes(data)
        entries.append({**meta, "sha256": sha, "bytes": len(data), "pdf_header": data.startswith(b"%PDF")})
        sizes[sha] = len(data)
    shards, _ = _pack(work, sizes, "canaries")
    (shard,) = shards
    task = {key: shard[key] for key in ("id", "path", "kind", "bytes")} | {"members": entries}
    _write_jsonl(CORPORA / "manifests" / "canaries" / "shards.jsonl", [task])
    corpora.commit()
    return task


@app.function(image=fetch_image, volumes={str(CORPORA): corpora, str(RESULTS): results}, memory=2048, timeout=1800)
def index_stage(stage: str) -> dict[str, Any]:
    """Deduplicate a stage's PDFs by SHA-256, the first by batch and member name kept, and write its shard index:
    each shard with the PDFs to read in it. The stage's manifests are copied to the results Volume, the record kept
    with the runs, and the earlier stages' are read from there."""
    corpora.reload()
    results.reload()
    manifests = CORPORA / "manifests" / stage
    if stage == "stage1":
        groups = STRESSFUL_BATCHES
        pattern = "stressful-{}.jsonl"
    else:
        groups = tuple(sorted(path.stem.removeprefix("unsafe-") for path in manifests.glob("unsafe-*.jsonl")))
        pattern = "unsafe-{}.jsonl"
    entries, shards = [], {}
    for group in groups:
        entries.extend(_read_jsonl(manifests / pattern.format(group)))
        shards.update({shard["id"]: shard for shard in _read_jsonl(manifests / f"shards-{group}.jsonl")})
    order = {group: index for index, group in enumerate(groups)}
    entries.sort(key=lambda entry: (order[entry.get("zip", entry["batch"])], entry["member"]))
    earlier = {
        entry["sha256"]
        for before in EARLIER_STAGES[stage]
        for entry in _read_jsonl(
            RESULTS / "manifests" / before / ("stressful.jsonl" if before == "stage1" else "unsafe.jsonl")
        )
    }
    primaries: dict[str, dict[str, Any]] = {}
    read_before = 0
    for entry in entries:
        if entry["sha256"] in primaries:
            primaries[entry["sha256"]]["aliases"].append(entry["member"])
        else:
            primaries[entry["sha256"]] = {**entry, "aliases": [], "read_before": entry["sha256"] in earlier}
            read_before += entry["sha256"] in earlier
    _write_jsonl(manifests / ("stressful.jsonl" if stage == "stage1" else "unsafe.jsonl"), primaries.values())
    members: dict[str, list[dict[str, Any]]] = {}
    for entry in primaries.values():
        if not entry["read_before"]:
            members.setdefault(entry["shard"], []).append(
                {key: entry[key] for key in ("corpus", "batch", "category", "member", "sha256", "bytes", "pdf_header")}
            )
    tasks = []
    for shard_id, shard in sorted(shards.items()):
        if shard_id in members:
            tasks.append({key: shard[key] for key in ("id", "path", "kind", "bytes")} | {"members": members[shard_id]})
    if stage == "stage1":
        tasks.extend(_read_jsonl(CORPORA / "manifests" / "canaries" / "shards.jsonl"))
        sources = {group: json.loads((manifests / f"sources-{group}.json").read_text()) for group in groups}
        (manifests / "sources.json").write_text(json.dumps(sources, indent=1))
    _write_jsonl(manifests / "shards.jsonl", tasks)
    corpora.commit()
    shutil.copytree(manifests, RESULTS / "manifests" / stage, dirs_exist_ok=True)
    results.commit()
    return {
        "stage": stage,
        "files": len(entries),
        "unique": len(primaries),
        "skipped_as_read_before": read_before,
        "tasks": len(tasks),
        "large": sum(task["kind"] == "large" for task in tasks),
        "pdfs_to_read": sum(len(task["members"]) for task in tasks),
        "bytes_to_read": sum(sum(member["bytes"] for member in task["members"]) for task in tasks),
    }


def _hard_reasons(row: dict[str, Any]) -> set[str]:
    """Why a document's row puts it in the hard set: each limit it lost a worker to, and each invariant it broke."""
    pages = row.get("pages") or {}
    lost = {*pages.get("render_errors", {}), *pages.get("text_errors", {}), row.get("doc_status")}
    lost |= {failure["error"] for failure in row.get("failures", [])}
    return {name for name in lost if name in LOST} | {invariant["name"] for invariant in row.get("invariants", [])}


@app.function(image=fetch_image, volumes={str(CORPORA): corpora, str(RESULTS): results}, memory=2048, timeout=1800)
def index_hard() -> dict[str, Any]:
    """Index the hard set: every PDF that, in any run so far but a smoke run, lost a worker to a limit or a crash, or
    broke an invariant, as tasks on the shards the corpora Volume holds it in, each member with why. Reading it
    after a change takes minutes where a stage takes a quarter of an hour. Canaries, which fail by design, are left
    out; so is a PDF the Volume does not hold, which is counted."""
    corpora.reload()
    results.reload()
    why: dict[str, set[str]] = {}
    for record in sorted((RESULTS / "runs").glob("*/shards/*.json")):
        run = record.parent.parent.name
        if run.endswith("-smoke"):
            continue
        for row in json.loads(record.read_text()).get("rows", []):
            if row.get("corpus") != "canaries" and (reasons := _hard_reasons(row)):
                why.setdefault(row["sha256"], set()).update(f"{run}: {reason}" for reason in sorted(reasons))
    held: dict[str, dict[str, Any]] = {}
    shards: dict[str, dict[str, Any]] = {}
    for path in sorted((CORPORA / "manifests").glob("stage*/*.jsonl")):
        if path.name.startswith(("unsafe-", "stressful-")):
            for entry in _read_jsonl(path):
                held.setdefault(entry["sha256"], entry)
        elif path.name.startswith("shards-"):
            shards.update({shard["id"]: shard for shard in _read_jsonl(path)})
    members: dict[str, list[dict[str, Any]]] = {}
    missing = []
    for sha, reasons in sorted(why.items()):
        entry = held.get(sha)
        if entry is None or entry["shard"] not in shards:
            missing.append({"sha256": sha, "why": sorted(reasons)})
            continue
        member = {key: entry[key] for key in ("corpus", "batch", "category", "member", "sha256", "bytes", "pdf_header")}
        members.setdefault(entry["shard"], []).append(member | {"why": sorted(reasons)})
    tasks = [
        {key: shards[shard_id][key] for key in ("id", "path", "kind", "bytes")} | {"members": found}
        for shard_id, found in sorted(members.items())
    ]
    manifests = CORPORA / "manifests" / "hard"
    _write_jsonl(manifests / "shards.jsonl", tasks)
    _write_jsonl(manifests / "missing.jsonl", missing)
    corpora.commit()
    shutil.copytree(manifests, RESULTS / "manifests" / "hard", dirs_exist_ok=True)
    results.commit()
    return {"pdfs": sum(len(found) for found in members.values()), "tasks": len(tasks), "not_held": len(missing)}


def _open_range(url: str, start: int, end: int, etag: str | None = None, timeout: int = 120) -> Any:
    """The response for bytes `start` to `end` of `url`; with `etag`, only of the object that ETag names (412 for any
    other). A server that answers with anything but those bytes, as one does a range it finds invalid, fails."""
    headers = {"Range": f"bytes={start}-{end}"} | ({"If-Match": f'"{etag}"'} if etag else {})
    response = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout)
    if response.status != 206:
        response.close()
        raise ValueError(f"{url}: asked for bytes {start}-{end}, answered {response.status}")
    return response


def _http_range(url: str, start: int, end: int, etag: str | None = None) -> bytes:
    """Bytes `start` to `end` of `url`, as _open_range fetches them."""
    with _open_range(url, start, end, etag) as response:
        return response.read()


def _zip_entries(url: str, size: int) -> list[dict[str, Any]]:
    """A remote ZIP's members, read from its central directory alone: each one's name, its size compressed and not,
    its compression method, and where its local header starts."""
    tail = _http_range(url, max(0, size - 65558), size - 1)
    end = tail.rfind(b"PK\x05\x06")
    _, _, _, _, count, directory_size, directory_offset, _ = struct.unpack("<IHHHHIIH", tail[end : end + 22])
    if 0xFFFFFFFF in (directory_size, directory_offset) or count == 0xFFFF:
        end64 = tail.rfind(b"PK\x06\x06")
        directory_size, directory_offset = struct.unpack("<QQ", tail[end64 + 40 : end64 + 56])
    directory = _http_range(url, directory_offset, directory_offset + directory_size - 1)
    members, position = [], 0
    while directory[position : position + 4] == b"PK\x01\x02":
        (method,) = struct.unpack("<H", directory[position + 10 : position + 12])
        crc, compressed, uncompressed = struct.unpack("<III", directory[position + 16 : position + 28])
        name_length, extra_length, comment_length = struct.unpack("<HHH", directory[position + 28 : position + 34])
        (offset,) = struct.unpack("<I", directory[position + 42 : position + 46])
        name = directory[position + 46 : position + 46 + name_length].decode("utf-8", "replace")
        extra = directory[position + 46 + name_length : position + 46 + name_length + extra_length]
        field = 0
        while field + 4 <= len(extra):
            header, length = struct.unpack("<HH", extra[field : field + 4])
            if header == 1:  # ZIP64: the 64-bit values, in this order, of the fields that are 0xFFFFFFFF
                values = iter(struct.unpack(f"<{length // 8}Q", extra[field + 4 : field + 4 + length // 8 * 8]))
                uncompressed = next(values) if uncompressed == 0xFFFFFFFF else uncompressed
                compressed = next(values) if compressed == 0xFFFFFFFF else compressed
                offset = next(values) if offset == 0xFFFFFFFF else offset
                break
            field += 4 + length
        members.append(
            {
                "name": name,
                "offset": offset,
                "compressed": compressed,
                "bytes": uncompressed,
                "method": method,
                "crc": crc,
            }
        )
        position += 46 + name_length + extra_length + comment_length
    return members


def _unsafe_set(name: str) -> str | None:
    """The UNSAFE-DOCS set a ZIP member is in: the directory under corpora-pdf/; None for a directory entry."""
    parts = name.split("/")
    return parts[1] if len(parts) > 2 and not name.endswith("/") else None


@app.function(image=fetch_image, volumes={str(CORPORA): corpora}, timeout=3600)
def discover_unsafe() -> list[dict[str, Any]]:
    """List UNSAFE-DOCS' corpora-pdf ZIPs, anonymously, and count from their central directories the files and bytes
    of each set every one holds; record each one's key, size, ETag and sets in manifests/unsafe-zips.json."""
    archives, token = [], None
    while True:
        query = f"?list-type=2&prefix={UNSAFE_PREFIX}&max-keys=1000"
        if token:
            query += "&continuation-token=" + urllib.parse.quote(token, safe="")
        with urllib.request.urlopen(BUCKET + query, timeout=120) as response:
            listing = response.read().decode()
        tree = ElementTree.fromstring(listing)
        namespace = {"s3": tree.tag.split("}")[0].strip("{")}
        for item in tree.findall("s3:Contents", namespace):
            key = item.findtext("s3:Key", "", namespace)
            if key.endswith(".zip"):
                etag = item.findtext("s3:ETag", "", namespace).strip('"')
                archives.append({"key": key, "bytes": int(item.findtext("s3:Size", "0", namespace)), "etag": etag})
        token = tree.findtext("s3:NextContinuationToken", namespaces=namespace)
        if not token:
            break

    def scan(archive: dict[str, Any]) -> dict[str, Any]:
        sets: dict[str, dict[str, int]] = {}
        for member in _zip_entries(BUCKET + archive["key"], archive["bytes"]):
            if (name := _unsafe_set(member["name"])) is not None:
                counts = sets.setdefault(name, {"files": 0, "bytes": 0})
                counts["files"] += 1
                counts["bytes"] += member["bytes"]
        return {**archive, "sets": sets}

    with ThreadPoolExecutor(32) as pool:
        found = list(pool.map(scan, archives))
    path = CORPORA / "manifests" / "unsafe-zips.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"bucket": BUCKET, "prefix": UNSAFE_PREFIX, "zips": found}, indent=1))
    corpora.commit()
    return found


def _unsafe_archive(found: dict[str, Any], sets: Iterable[str]) -> dict[str, Any]:
    """The archive to ingest for the members of `sets` in one UNSAFE-DOCS ZIP that discover_unsafe found."""
    return {
        "url": BUCKET + found["key"],
        "bytes": found["bytes"],
        "etag": found["etag"],
        "name": Path(found["key"]).stem,
        "corpus": "unsafe",
        "sets": sorted(sets),
    }


def _fetch_member(url: str, etag: str, member: dict[str, Any], path: Path) -> None:
    """Write one member of a remote ZIP to `path`, fetched by its byte range from the object `etag` names, and
    inflated; one that inflates to more than its central directory says, or to bytes of another CRC-32, fails."""
    if member["method"] not in (0, 8):
        raise ValueError(f"{url}: {member['name']} is compressed with method {member['method']}")
    offset = member["offset"]
    name_length, extra_length = struct.unpack("<HH", _http_range(url, offset + 26, offset + 29, etag))
    start = offset + 30 + name_length + extra_length
    if member["compressed"] == 0:  # no range holds no bytes
        path.write_bytes(b"")
        if member["bytes"] or member["crc"]:
            raise ValueError(f"{url}: {member['name']} is {member['bytes']} bytes in none")
        return
    inflate = zlib.decompressobj(-15) if member["method"] == 8 else None
    written = crc = 0
    with (
        _open_range(url, start, start + member["compressed"] - 1, etag, timeout=300) as response,
        path.open("wb") as target,
    ):
        while chunk := response.read(MIB):
            data = chunk if inflate is None else inflate.decompress(chunk)
            written += len(data)
            if written > member["bytes"]:
                raise ValueError(f"{url}: {member['name']} inflates past its {member['bytes']} bytes")
            crc = zlib.crc32(data, crc)
            target.write(data)
        if inflate is not None:
            rest = inflate.flush()
            crc = zlib.crc32(rest, crc)
            target.write(rest)
    if crc != member["crc"]:
        raise ValueError(f"{url}: {member['name']} has CRC-32 {crc:08x}, not {member['crc']:08x}")


def _ranged(archive: dict[str, Any], work: Path) -> tuple[dict[str, Any], Iterator[tuple[str, Any]]]:
    """What is fetched of a remote ZIP for the members of its `sets`, and each such member's name and a readable,
    fetched by byte range, 8 at a time, from the object its ETag names."""
    url, etag = archive["url"], archive["etag"]
    wanted = [
        member for member in _zip_entries(url, archive["bytes"]) if _unsafe_set(member["name"]) in archive["sets"]
    ]
    source = {"url": url, "etag": etag, "zip_bytes": archive["bytes"], "members": len(wanted)}
    source["bytes"] = sum(member["compressed"] for member in wanted)

    def fetch(numbered: tuple[int, dict[str, Any]]) -> tuple[str, Path]:
        number, member = numbered
        path = work / f"member-{number}"
        _fetch_member(url, etag, member, path)
        return member["name"], path

    def files() -> Iterator[tuple[str, Any]]:
        began = time.monotonic()
        with ThreadPoolExecutor(8) as pool:
            for name, path in pool.map(fetch, enumerate(wanted)):
                with path.open("rb") as data:
                    yield name, data
                path.unlink()
        source["download_seconds"] = round(time.monotonic() - began, 1)

    return source, files()


def _download(archive: dict[str, Any], path: Path) -> dict[str, Any]:
    """Download an archive to `path`, checked against the size and MD5 it is pinned to, if any; what was fetched."""
    sha256, md5 = hashlib.sha256(), hashlib.md5()
    began = time.monotonic()
    with urllib.request.urlopen(archive["url"], timeout=300) as response, path.open("wb") as target:
        stream = _Hashing(response, sha256)
        while chunk := stream.read(16 * MIB):
            md5.update(chunk)
            target.write(chunk)
    if "bytes" in archive and stream.count != archive["bytes"]:
        raise ValueError(f"{archive['url']}: read {stream.count} bytes of {archive['bytes']}")
    if "md5" in archive and base64.b64encode(md5.digest()).decode() != archive["md5"]:
        raise ValueError(f"{archive['url']}: MD5 is not the pinned {archive['md5']}")
    return {
        "url": archive["url"],
        "bytes": stream.count,
        "sha256": sha256.hexdigest(),
        "download_seconds": round(time.monotonic() - began, 1),
    }


def _files(path: Path, work: Path, templates: bool) -> Iterator[tuple[str, Any]]:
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
                    with _extract(archive, member) as data:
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


@app.function(
    image=fetch_image,
    volumes={str(CORPORA): corpora},
    cpu=(1.0, 2.0),
    memory=2048,
    timeout=7200,
    retries=1,
    max_containers=20,
)
def ingest_archive(archive: dict[str, Any], stage: str) -> dict[str, Any]:
    """Shard one archive's PDFs: with `sets`, the members of those UNSAFE-DOCS sets, each fetched alone from the ZIP;
    otherwise the whole archive, downloaded, and every member of it named with one of its `suffixes` (.pdf if it
    has none; every member if they are None) or starting with %PDF. An archive the stage already holds from the same
    URL is left as it is."""
    name = archive["name"]
    manifests = CORPORA / "manifests" / stage
    held = manifests / f"sources-{name}.json"
    corpora.reload()
    if held.exists() and json.loads(held.read_text())["url"] == archive["url"]:
        return {"name": name, "held": True}
    work = Path(tempfile.mkdtemp(prefix=f"{name}-"))
    path = work / "archive"
    if archive.get("sets"):
        source, files = _ranged(archive, work)
    else:
        source = _download(archive, path)
        files = _files(path, work, archive.get("templates", False))
    began = time.monotonic()
    suffixes = archive.get("suffixes", (".pdf",))
    entries, sizes = [], {}
    for member, data in files:
        readable = data
        if archive.get("sets"):
            corpus = _unsafe_set(member)
        else:
            head = data.read(5)
            if suffixes is not None and not member.lower().endswith(suffixes) and not head.startswith(b"%PDF"):
                continue
            readable = _Prefixed(head, data)
            corpus = archive["corpus"]
        sha, size, pdf_header = _store(readable, work)
        entries.append(
            {
                "corpus": corpus,
                "batch": corpus,
                "zip": name,
                "category": corpus,
                "member": member,
                "sha256": sha,
                "bytes": size,
                "pdf_header": pdf_header,
            }
        )
        sizes[sha] = size
    path.unlink(missing_ok=True)
    shards, shard_of = _pack(work, sizes, f"{stage}/{archive['corpus']}/{name}")
    shutil.rmtree(work, ignore_errors=True)
    for entry in entries:
        entry["shard"] = shard_of[entry["sha256"]]
    _write_jsonl(manifests / f"unsafe-{name}.jsonl", entries)
    _write_jsonl(manifests / f"shards-{name}.jsonl", shards)
    held.write_text(json.dumps(source, indent=1))
    corpora.commit()
    return {
        "name": name,
        "files": len(entries),
        "unique": len(sizes),
        "shards": len(shards),
        **source,
        "seconds": round(time.monotonic() - began, 1),
    }


# Phase 0: pdfguard's Linux internals, as Modal's gVisor runtime presents them.


@app.function(image=canary_image, cpu=(1.0, 2.0), memory=(2048, 4096), timeout=900)
def canary_checks() -> dict[str, Any]:
    import modal_soak_core as core

    import pdfguard
    from pdfguard._footprint import footprint

    sys.path.insert(0, "/src/tests")
    import pdfs  # ty: ignore[import-not-found]  # tests/, found on the path above in the container

    checks: dict[str, dict[str, Any]] = {}
    shm_before = core.shm_segments()
    work = Path(tempfile.mkdtemp(prefix="canary-"))
    files = {}
    for name in ("drawing", "poster", "explosive", "gallery"):
        files[name] = work / f"{name}.pdf"
        files[name].write_bytes(getattr(pdfs, name)())

    # 1. The test suite.
    tests = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/test_read.py",
            "tests/test_limits.py",
            "tests/test_pypdfium2.py",
        ],
        cwd="/src",
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    checks["pytest"] = {"ok": tests.returncode == 0, "returncode": tests.returncode, "tail": tests.stdout[-3000:]}

    # 2. /proc/<pid>/status counts a process's memory, and a worker over the limit is stopped with MemoryExceeded.
    hold = 300
    probe = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                f"import sys; b = bytearray({hold} * 2**20); b[::4096] = b'1' * len(b[::4096]); "
                "print('ready', flush=True); sys.stdin.read()"
            ),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert probe.stdout is not None
    probe.stdout.readline()
    counted = footprint(probe.pid) / MIB
    import psutil

    rss = psutil.Process(probe.pid).memory_info().rss / MIB
    probe.kill()
    probe.wait()
    checks["footprint_counts_memory"] = {
        "ok": hold <= counted <= hold + 64,
        "held_mib": hold,
        "footprint_mib": round(counted, 1),
        "psutil_rss_mib": round(rss, 1),
    }
    peak = [0]
    with pdfguard.open(files["explosive"], limits=pdfguard.Limits(memory_mib=256)) as document:
        pid = document.worker_pids[0]
        oom_score_adj = Path(f"/proc/{pid}/oom_score_adj").read_text().strip()
        stop = threading.Event()

        def watch() -> None:
            while not stop.is_set():
                peak[0] = max(peak[0], footprint(pid))
                time.sleep(0.005)

        watcher = threading.Thread(target=watch)
        watcher.start()
        began = time.perf_counter()
        try:
            document.render(1, long_edge=512)
            outcome = "rendered"
        except pdfguard.PdfError as error:
            outcome = type(error).__name__
        seconds = time.perf_counter() - began
        stop.set()
        watcher.join()
        after = [document.text(0), document.text(2)]
    checks["memory_exceeded_not_container_oom"] = {
        "ok": outcome == "MemoryExceeded" and after == ["Before", "After"],
        "outcome": outcome,
        "seconds": round(seconds, 2),
        "peak_seen_mib": peak[0] // MIB,
        "pages_after": after,
        "worker_oom_score_adj": oom_score_adj,
    }

    # 3. Bitmaps through /dev/shm: posix_fallocate takes their room.
    shm = os.statvfs("/dev/shm")
    sizes = {}
    try:
        with pdfguard.open(files["drawing"]) as document:
            small = document.render(0)
        with pdfguard.open(files["poster"]) as document:
            large = document.render(0, long_edge=4000, color="rgb")
        sizes = {
            "gray": [small.width, small.height, len(small.data)],
            "rgb": [large.width, large.height, len(large.data)],
        }
        ok = small.complete and large.complete and len(large.data) == 4000 * 4000 * 3
        error = None
    except Exception as raised:
        ok, error = False, f"{type(raised).__name__}: {raised}"
    checks["shm_bitmaps"] = {"ok": ok, "error": error, "sizes": sizes, "shm_mib": shm.f_frsize * shm.f_blocks // MIB}

    # 4. The worker imports cleanly with -P, and nothing is left behind.
    imported = subprocess.run(
        [sys.executable, "-P", "-c", "import pdfguard._worker"], capture_output=True, text=True, check=False
    )
    time.sleep(0.5)
    left = core.workers()
    leaked = sorted(core.shm_segments() - shm_before)
    checks["clean_worker"] = {
        "ok": imported.returncode == 0 and left == 0 and not leaked,
        "import": imported.returncode,
        "stderr": imported.stderr[-500:],
        "workers_left": left,
        "shm_leaked": leaked,
        "pdfium_in_caller": sorted({"pypdfium2", "pypdfium2_raw"} & sys.modules.keys()),
    }
    shutil.rmtree(work, ignore_errors=True)
    return {"checks": checks, "environment": _environment()}


def _failures(row: dict[str, Any], page: int) -> dict[str, str]:
    return {
        failure["op"]: failure.get("recovery") or failure["error"]
        for failure in row["failures"]
        if failure["page"] == page
    }


def _canary_expectations(default: dict[str, Any], tight: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """What the canary shard must give: under the benchmark's limits, and under a 2 s time limit."""
    lost = {"TimedOut", "MemoryExceeded", "Crashed"}
    rows = {row["member"]: row for row in default["rows"]}
    tight_rows = {row["member"]: row for row in tight["rows"]}
    explosive = rows["tests/pdfs.py::explosive"]
    gallery = tight_rows["tests/pdfs.py::gallery"]
    all_rows = default["rows"] + tight["rows"]
    out = {
        "no_invariants": {
            "ok": not any(row["invariants"] for row in all_rows)
            and not default["invariants"]
            and not tight["invariants"],
            "found": [row["invariants"] for row in all_rows if row["invariants"]],
        },
        "all_read": {"ok": all(row["doc_status"] == "read" for row in all_rows)},
        "explosive_page_1_lost_others_read": {
            "ok": explosive["failures_total"] == 2
            and _failures(explosive, 1).keys() == {"render", "text"}
            and {failure["error"] for failure in explosive["failures"]} <= lost,
            "failures": explosive["failures"],
        },
        "gallery_2s_times_out_partial_then_reads_page_1": {
            "ok": _failures(gallery, 0) == {"render": "recovered_partial"} and not _failures(gallery, 1),
            "failures": gallery["failures"],
        },
        "gallery_at_benchmark_limits": {"ok": True, "failures": rows["tests/pdfs.py::gallery"]["failures"]},
    }
    return out


@app.local_entrypoint()
def canary(out: str = "bench-results/canary.json") -> None:
    """Phase 0: check pdfguard's Linux internals on Modal, then read the canary shard through the locked-down worker."""
    report = canary_checks.remote()
    task = build_canaries.remote()
    config = dict(DEFAULT_CONFIG)
    default = run_shard.remote(task, config)
    tight = run_shard.remote(task, {**config, "timeout_s": 2.0})
    report["shard"] = _canary_expectations(default, tight)
    report["shard_environment"] = default["env"]
    report["shard_seconds"] = {"default": default["seconds"], "tight": tight["seconds"]}
    passed = all(check["ok"] for check in (*report["checks"].values(), *report["shard"].values()))
    report["passed"] = passed
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(json.dumps(report, indent=1) + "\n")
    for group in ("checks", "shard"):
        for name, check in report[group].items():
            print(f"{'PASS' if check['ok'] else 'FAIL'}  {group}.{name}")
    print(json.dumps(report["environment"], indent=1))
    if not passed:
        raise SystemExit(f"Phase 0 failed: see {out}")


@app.local_entrypoint()
def ingest_stage1() -> None:
    """Stream all six Stressful batches into shards, build the canary shard, and index the stage."""
    print(json.dumps({key: build_canaries.remote()[key] for key in ("id", "bytes")}))
    for outcome in ingest_stressful_batch.map(STRESSFUL_BATCHES, return_exceptions=True):
        print(outcome if isinstance(outcome, BaseException) else json.dumps(outcome))
    print(json.dumps(index_stage.remote("stage1"), indent=1))


@app.local_entrypoint()
def ingest_stage2() -> None:
    """Find the UNSAFE-DOCS afl-cmin sets, shard them, and index the stage, leaving out what stage 1 read."""
    found = discover_unsafe.remote()
    archives = [_unsafe_archive(each, set(UNSAFE_SETS) & each["sets"].keys()) for each in found]
    archives = [archive for archive in archives if archive["sets"]]
    print(f"{len(archives)} ZIPs hold afl-cmin sets")
    for outcome in ingest_archive.map(archives, ["stage2"] * len(archives), return_exceptions=True):
        print(outcome if isinstance(outcome, BaseException) else json.dumps(outcome))
    print(json.dumps(index_stage.remote("stage2"), indent=1))


@app.local_entrypoint()
def ingest_stage2b() -> None:
    """Shard every PDF of the stage 2b ZIPs and index the stage, leaving out what stages 1 and 2 read."""
    archives = [
        {"url": BUCKET + key, "bytes": size, "name": Path(key).stem, "corpus": corpus}
        for corpus, key, size in STAGE2B_ARCHIVES
    ]
    for outcome in ingest_archive.map(archives, ["stage2b"] * len(archives), return_exceptions=True):
        print(outcome if isinstance(outcome, BaseException) else json.dumps(outcome))
    print(json.dumps(index_stage.remote("stage2b"), indent=1))


@app.local_entrypoint()
def ingest_stage3() -> None:
    """Shard the PDFs of every stage 3 source and index the stage, leaving out what the earlier stages read."""
    archives = [{"name": source["corpus"], **source} for source in STAGE3_SOURCES]
    for outcome in ingest_archive.map(archives, ["stage3"] * len(archives), return_exceptions=True):
        print(outcome if isinstance(outcome, BaseException) else json.dumps(outcome))
    print(json.dumps(index_stage.remote("stage3"), indent=1))


def _stage4_unsafe(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The UNSAFE-DOCS ZIPs stage 4 reads from, each with the sets to read in it: every one holding a set of
    STAGE4_UNSAFE_SETS, and the ZIPs STAGE4_UNSAFE_SAMPLED names for the others."""
    stems = {Path(each["key"]).stem.removeprefix("corpora-pdf-"): each for each in found}
    sampled: dict[str, set[str]] = {}
    for name, zips in STAGE4_UNSAFE_SAMPLED.items():
        for stem in zips:
            if stem not in stems or name not in stems[stem]["sets"]:
                raise ValueError(f"no UNSAFE-DOCS ZIP corpora-pdf-{stem}.zip holds {name}")
            sampled.setdefault(stems[stem]["key"], set()).add(name)
    missing = [name for name in STAGE4_UNSAFE_SETS if not any(name in each["sets"] for each in found)]
    if missing:
        raise ValueError(f"no UNSAFE-DOCS ZIP holds {missing}")
    archives = []
    for each in found:
        sets = (set(STAGE4_UNSAFE_SETS) & each["sets"].keys()) | sampled.get(each["key"], set())
        if sets:
            archives.append(_unsafe_archive(each, sets))
    return archives


@app.local_entrypoint()
def ingest_stage4() -> None:
    """Shard the PDFs of every stage 4 source and index the stage, leaving out what the earlier stages read."""
    archives = _stage4_unsafe(discover_unsafe.remote()) + [{"name": s["corpus"], **s} for s in STAGE4_SOURCES]
    for outcome in ingest_archive.map(archives, ["stage4"] * len(archives), return_exceptions=True):
        print(outcome if isinstance(outcome, BaseException) else json.dumps(outcome))
    print(json.dumps(index_stage.remote("stage4"), indent=1))


@app.local_entrypoint()
def hard_set() -> None:
    """Index the hard set from every run so far, to read with `bench --stage hard`."""
    print(json.dumps(index_hard.remote(), indent=1))


@app.local_entrypoint()
def bench(
    run_id: str,
    stage: str = "stage1",
    max_shards: int = 0,
    long_edge: int = 512,
    timeout_s: float = 10.0,
    memory_mib: int = 1024,
    spare_workers: int = 0,
    single_use_containers: bool = False,
    budget_usd: float = 10.0,
    cycle_cap_usd: float = 25.0,
) -> None:
    """Read every page of every PDF of a stage, or of `--max-shards` of its shards."""
    config = {
        **DEFAULT_CONFIG,
        "long_edge": long_edge,
        "timeout_s": timeout_s,
        "memory_mib": memory_mib,
        "spare_workers": spare_workers,
    }
    summary = run_benchmark.remote(run_id, stage, config, max_shards, budget_usd, cycle_cap_usd, single_use_containers)
    print(json.dumps({"run": summary["run"], "total": summary["total"], "invariants": summary["invariants"]}, indent=1))


@app.local_entrypoint()
def report(run_id: str, out: str = "bench-results") -> None:
    """Copy a run's summary and violations to `out`/<run id>/, and print its tables."""
    sys.path.insert(0, str(Path(__file__).parent))
    import modal_soak_core as core

    folder = Path(out) / run_id
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("summary.json", "violations.jsonl"):
        data = b"".join(results.read_file(f"runs/{run_id}/{name}"))
        (folder / name).write_bytes(data)
        print(f"wrote {folder / name} ({len(data):,} bytes)")
    print(core.markdown(json.loads((folder / "summary.json").read_text())))
