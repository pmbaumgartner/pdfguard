"""Stress pdfguard on Modal: read every page of every PDF of public datasets of broken, hostile and unusual PDFs, and
check that pdfguard keeps its guarantees. No PDF is ever downloaded to the machine that runs this script. See
scripts/README.md for how to run it, and bench_datasets.py for the datasets.

    uv run --group bench modal run scripts/modal_bench.py::canary
    uv run --group bench modal run --detach scripts/modal_bench.py::ingest
    uv run --group bench modal run scripts/modal_bench.py::bench --run-id smoke --max-shards 5
    uv run --group bench modal run --detach scripts/modal_bench.py::bench --run-id everything
    uv run --group bench modal run scripts/modal_bench.py::report --run-id everything

Ingestion fetches each dataset's archives into containers and packs their PDFs, unparsed, into tar shards on the
`pdfguard-datasets` Volume. An archive the Volume already holds is not fetched again, so running the ingest again only
fills in what is missing. Of an UNSAFE-DOCS ZIP, only the members of the set wanted are fetched, by byte range.

A benchmark is a stress run of pdfguard over the datasets, timed and costed. Its coordinator plans it as tasks, each a
shard and the PDFs to read from it: every PDF of the datasets, read once however many of them hold it, or with
`--failed-in`, only those that lost a worker or broke an invariant in an earlier run. It hands the tasks to locked-down
workers (no network, no access to Modal, the datasets mounted read-only), which read every page of every PDF with
scripts/stress.py and return a row for each: one PDF's outcome. The coordinator writes each task's rows, as a record of
the task, to the `pdfguard-results` Volume as they come, so a run resumes where it stopped. A task whose container is
lost is read again one PDF at a time, each in a container of its own, to find the PDF that lost it. The summary counts
each PDF in every dataset that holds it.

Every run is held to a spending budget: the coordinator stops handing out tasks once its estimate of what the
workers have cost passes `--budget-usd`, or once the Workspace's metered cost for the month passes `--cycle-cap-usd`.
"""

import asyncio
import hashlib
import itertools
import json
import math
import os
import platform
import shutil
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from typing import Any

import modal
from bench_archives import SHARD_FILES, Prefixed, archive_members, download, extract, pack, store
from bench_datasets import BUCKET, DATASETS, TESTS, UNSAFE_PREFIX, Dataset
from remote_zip import fetch_member, zip_entries

ROOT = Path(__file__).resolve().parent.parent
DATASETS_ROOT = Path("/datasets")
RESULTS = Path("/results")
MIB = 2**20
# What Modal charges on the Starter plan, from `modal billing rates`, in dollars an hour. A container is charged for
# the larger of what it requests and what it uses.
CPU_RATE = 0.0473  # a core
MEMORY_RATE = 0.008  # a GiB
OVERHEAD = 1.3  # what containers use past their request, and their start and idle time, on top of the calls' time
LONG_DOC_BUDGET_S = 3000.0  # how long run_large_shard and run_isolated_pdf give a document
SHARD_TIMEOUT_S = 1800  # how long run_shard has
LONG_TIMEOUT_S = 3600  # how long run_large_shard and run_isolated_pdf have


def _default_config() -> dict[str, Any]:
    """What a benchmark reads with unless told otherwise: stress.Config's settings, and LONG_DOC_BUDGET_S."""
    import stress

    return {**asdict(stress.Config()), "long_doc_budget_s": LONG_DOC_BUDGET_S}


app = modal.App("pdfguard-stress")
datasets_volume = modal.Volume.from_name("pdfguard-datasets", create_if_missing=True, version=2)
results = modal.Volume.from_name("pdfguard-results", create_if_missing=True, version=2)


def _with_scripts(image: modal.Image, *names: str) -> modal.Image:
    """`image` with these modules of scripts/, beside this one: Modal adds only the file it runs to a container."""
    for name in names:
        image = image.add_local_file(ROOT / "scripts" / f"{name}.py", f"/root/{name}.py")
    return image


_IMPORTED = ("bench_archives", "bench_datasets", "remote_zip")  # what this file imports, in every container
fetch_image = _with_scripts(modal.Image.debian_slim(python_version="3.13"), *_IMPORTED)
_pdfguard_image = (
    modal.Image.debian_slim(python_version="3.13")
    .apt_install("fonts-dejavu-core", "fonts-liberation")
    .uv_pip_install("pypdfium2>=5.14,<6", "psutil>=7")
    .add_local_file(ROOT / "pyproject.toml", "/src/pyproject.toml", copy=True)
    .add_local_file(ROOT / "README.md", "/src/README.md", copy=True)
    .add_local_file(ROOT / "LICENSE", "/src/LICENSE", copy=True)  # pyproject.toml's license-files
    .add_local_dir(ROOT / "src", "/src/src", copy=True, ignore=["**/__pycache__"])
    # Installed, so that `python -P -m pdfguard._worker` finds it wherever it starts.
    .run_commands("pip install --no-deps /src")
)
bench_image = _with_scripts(_pdfguard_image, *_IMPORTED, "stress")
canary_image = _with_scripts(
    _pdfguard_image.uv_pip_install("pytest>=9.2.0", "pillow>=13.0.0", "numpy>=2.5.5").add_local_dir(
        ROOT / "tests", "/src/tests", ignore=["**/__pycache__"]
    ),
    *_IMPORTED,
    "stress",
    "bench_canary",
)

# The functions that read PDFs: nothing they could reach is worth having.
_LOCKED_DOWN: dict[str, Any] = {
    "image": bench_image,
    "volumes": {str(DATASETS_ROOT): datasets_volume.with_mount_options(read_only=True)},
    "cpu": (1.0, 2.0),
    "memory": (2048, 4096),  # one worker of memory_mib=1024 and room for its spikes between two samples
    "retries": 0,
    "block_network": True,
    "restrict_modal_access": True,
    "scaledown_window": 10,
}
_WORKER_RATE = (1.0 * CPU_RATE + 2.0 * MEMORY_RATE) / 3600  # dollars a second, at the request


def _cost(seconds: float) -> float:
    """What a worker is estimated to cost for `seconds` of calls."""
    return seconds * _WORKER_RATE * OVERHEAD


# Reading shards.


def _run_task(task: dict[str, Any], config: dict[str, Any], timeout_s: float, doc_budget_s: float) -> dict[str, Any]:
    """Read every PDF of the task's shard that the task names; stop starting new ones in time to return within
    `timeout_s`, and hand back the rest."""
    import stress

    import pdfguard

    began = time.monotonic()
    values: dict[str, Any] = {key: config[key] for key in stress.Config.__dataclass_fields__ if key in config}
    values["doc_budget_s"] = doc_budget_s
    settings = stress.Config(**values)
    last_start = timeout_s - doc_budget_s - 120  # the latest a document may start and still finish in time
    work = Path(tempfile.mkdtemp(prefix="shard-"))
    rows: list[dict[str, Any]] = []
    leftovers: list[dict[str, Any]] = []
    memory = stress.Memory()
    pdfguard.set_spare_workers(settings.spare_workers)
    try:
        with tarfile.open(DATASETS_ROOT / task["path"]) as archive:
            for position, entry in enumerate(task["pdfs"]):
                if time.monotonic() - began > last_start:
                    leftovers = task["pdfs"][position:]
                    break
                member = archive.getmember(f"{entry['sha256']}.pdf")
                path = work / member.name  # named by its SHA-256 at ingestion: nothing to escape /tmp with
                with extract(archive, member) as source, path.open("wb") as target:
                    shutil.copyfileobj(source, target, 16 * MIB)
                try:
                    rows.append({**entry, **stress.stress_document(path, settings)})
                finally:
                    path.unlink(missing_ok=True)
                memory.sample()
    finally:
        pdfguard.set_spare_workers(0)
        shutil.rmtree(work, ignore_errors=True)
    invariants = []
    if memory.drifted():
        invariants.append({"name": "caller_rss_drift", "memory_mib": memory.mib()})
    if (left := stress.workers()) != 0:
        invariants.append({"name": "leaked_workers", "count": left, "where": "end of task"})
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


@app.function(**_LOCKED_DOWN, timeout=SHARD_TIMEOUT_S, max_containers=60)
def run_shard(task: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    return _run_task(task, config, SHARD_TIMEOUT_S, config["doc_budget_s"])


# No ephemeral_disk: Modal's least is 512 GiB, which it bills as 25.6 GiB of memory, and is already every
# container's quota.
@app.function(**_LOCKED_DOWN, timeout=LONG_TIMEOUT_S, max_containers=4)
def run_large_shard(task: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    return _run_task(task, config, LONG_TIMEOUT_S, config["long_doc_budget_s"])


@app.function(**_LOCKED_DOWN, timeout=LONG_TIMEOUT_S, max_containers=60, single_use_containers=True)
def run_isolated_pdf(task: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """A task in a container of its own: one PDF of a shard whose container was lost, or, with
    `--single-use-containers`, every shard."""
    return _run_task(task, config, LONG_TIMEOUT_S, config["long_doc_budget_s"])


# The coordinator.


def _task_key(task_id: str) -> str:
    return task_id.replace("/", "__").replace("#", "--")


def _billed_so_far() -> float | None:
    """The Workspace's metered cost this month, before credits; None where it cannot be read."""
    try:
        return float(modal.Workspace.from_context().billing.summary().metered_cost)
    except Exception as error:
        print(f"billing summary unavailable: {type(error).__name__}: {error}", flush=True)
        return None


def _dataset_names(text: str | None) -> list[str]:
    """The datasets a comma-separated `text` names, in the order of DATASETS; every one if None."""
    if text is None:
        return list(DATASETS)
    names = {name.strip() for name in text.split(",") if name.strip()}
    if unknown := sorted(names - DATASETS.keys()):
        raise ValueError(f"no dataset is named {unknown}: bench_datasets.DATASETS has {sorted(DATASETS)}")
    return [name for name in DATASETS if name in names]


def _plan(
    datasets: list[str], failed_in: str | None, max_shards: int
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """The tasks that read every PDF of `datasets` once, from the shard of its first copy, each PDF naming every one
    of the datasets that holds it; and the source of each archive they came from, by dataset. With `failed_in`, only
    the PDFs that lost a worker or broke an invariant in that run; with `max_shards`, that many tasks, spread over
    the datasets."""
    import stress

    firsts: dict[str, dict[str, Any]] = {}  # each PDF's first copy, by SHA-256
    shards: dict[str, dict[str, Any]] = {}
    sources: dict[str, dict[str, Any]] = {}
    for dataset in datasets:
        # An archive's source is written last: one without it was not ingested whole.
        held = sorted(path.parent for path in (DATASETS_ROOT / "archives" / dataset).glob("*/source.json"))
        if not held:
            raise ValueError(f"{dataset} has no archive on the Volume: ingest it with --datasets {dataset}")
        sources[dataset] = {archive.name: json.loads((archive / "source.json").read_text()) for archive in held}
        for archive in held:
            shards.update({shard["id"]: shard for shard in _read_jsonl(archive / "shards.jsonl")})
            for entry in sorted(_read_jsonl(archive / "pdfs.jsonl"), key=lambda entry: entry["member"]):
                first = firsts.setdefault(entry["sha256"], {**entry, "datasets": []})
                if dataset not in first["datasets"]:
                    first["datasets"].append(dataset)
    if failed_in is not None:
        failed = {row["sha256"] for row in _rows(failed_in) if stress.why_failed(row)}
        if gone := len(failed - firsts.keys()):
            print(f"{gone} PDFs that failed in {failed_in} are in none of the datasets now", flush=True)
        firsts = {sha: entry for sha, entry in firsts.items() if sha in failed}
    by_shard: dict[str, list[dict[str, Any]]] = {}
    for entry in firsts.values():
        by_shard.setdefault(entry.pop("shard"), []).append(entry)
    tasks = [
        {key: shards[shard_id][key] for key in ("id", "path", "kind", "bytes")} | {"pdfs": found}
        for shard_id, found in sorted(by_shard.items())
    ]
    if max_shards:
        tasks = _spread(tasks, max_shards)
    tasks.sort(key=lambda task: -task["bytes"])  # the largest first, so that none is left to finish alone
    return tasks, sources


def _spread(tasks: list[dict[str, Any]], count: int) -> list[dict[str, Any]]:
    """`count` of the tasks, taken from each dataset in turn, and spread over each dataset's own."""
    by_dataset: dict[str, list[dict[str, Any]]] = {}
    for task in tasks:
        by_dataset.setdefault(task["id"].split("/")[0], []).append(task)  # a shard's id starts with its dataset
    if not by_dataset:
        return []
    each = math.ceil(count / len(by_dataset))
    spread = [
        [found[index * len(found) // taken] for index in range(taken)]
        for found in by_dataset.values()
        if (taken := min(each, len(found)))
    ]
    return [task for turn in itertools.zip_longest(*spread) for task in turn if task is not None][:count]


def _rows(run_id: str) -> Iterator[dict[str, Any]]:
    """Every row the run `run_id` has written."""
    records = sorted((RESULTS / "runs" / run_id / "tasks").glob("*.json"))
    if not records:
        raise ValueError(f"run {run_id} has written no rows")
    for path in records:
        yield from json.loads(path.read_text())["rows"]


@app.function(
    image=bench_image,
    volumes={str(DATASETS_ROOT): datasets_volume.with_mount_options(read_only=True), str(RESULTS): results},
    cpu=0.25,
    memory=2048,  # the plan holds an entry for every PDF of the datasets
    timeout=21600,
)
async def run_benchmark(
    run_id: str,
    datasets: list[str],
    failed_in: str | None,
    config: dict[str, Any],
    max_shards: int,
    budget_usd: float,
    cycle_cap_usd: float,
    single_use: bool,
    concurrency: int = 60,
    max_isolated: int = 300,
) -> dict[str, Any]:
    run_dir = RESULTS / "runs" / run_id
    done_dir = run_dir / "tasks"
    done_dir.mkdir(parents=True, exist_ok=True)
    config_path = run_dir / "config.json"
    settings = {
        "datasets": datasets,
        "failed_in": failed_in,
        "config": config,
        "max_shards": max_shards,
        "single_use": single_use,
    }
    if config_path.exists() and json.loads(config_path.read_text()) != settings:
        raise ValueError(f"run {run_id} was started with other settings: {config_path.read_text()}")
    config_path.write_text(json.dumps(settings, indent=1))

    planned = run_dir / "tasks.jsonl"  # made as the run starts: a resumed run reads what it set out to
    if planned.exists():
        tasks = _read_jsonl(planned)
    else:
        tasks, sources = _plan(datasets, failed_in, max_shards)
        _write_jsonl(planned, tasks)
        (run_dir / "sources.json").write_text(json.dumps(sources, indent=1))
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

    def function_for(task: dict[str, Any]) -> modal.Function[..., dict[str, Any], dict[str, Any]]:
        """The function that reads a task, by its kind: `shard`, PDFs of a shard; `large`, the one PDF of a shard
        over LARGE_BYTES, given longer; `isolated`, one PDF of a task whose container was lost, in a container of
        its own. With `single_use`, every task has a container of its own."""
        if task["kind"] == "isolated" or single_use:
            return run_isolated_pdf
        return run_large_shard if task["kind"] == "large" else run_shard

    def container_lost(task: dict[str, Any], message: str) -> None:
        """A task whose container was lost: read each of its PDFs again, alone in a container, to find the one
        that lost it; past `max_isolated` of them, or for one PDF already alone, record the loss."""
        if task["kind"] == "isolated":
            save(
                task,
                {
                    "error": message,
                    "cost_usd": 0.0,
                    "rows": [_container_lost_row(entry, message) for entry in task["pdfs"]],
                },
            )
            return
        state["lost"].append(task["id"])
        room = max(0, max_isolated - state["isolated"])
        alone, rest = task["pdfs"][:room], task["pdfs"][room:]
        state["isolated"] += len(alone)
        for entry in alone:
            schedule({**task, "id": f"{task['id']}#{entry['sha256'][:16]}", "kind": "isolated", "pdfs": [entry]})
        rows = [_container_lost_row(entry, message) for entry in rest]
        save(task, {"error": message, "cost_usd": 0.0, "isolated_pdfs": len(alone), "rows": rows})
        if len(state["lost"]) > 20 and not state["stopped"]:
            state["stopped"] = f"{len(state['lost'])} tasks lost their containers: something is wrong beyond a PDF"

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
                    state["spent"] += _cost(seconds)
                    message = f"{type(error).__name__}: {error}"[:2000]
                    print(f"task {task['id']} lost its container after {seconds:.0f}s: {message}", flush=True)
                    container_lost(task, message)
                    continue
                cost = _cost(result["seconds"])
                state["spent"] += cost
                for number, chunk in enumerate(_chunks(result.pop("leftovers"), SHARD_FILES), 1):
                    schedule({**task, "id": f"{task['id']}+{number}", "pdfs": chunk})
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
    summary = _summarize_run(
        run_dir,
        {
            "run_id": run_id,
            "settings": settings,
            "tasks": len(tasks),
            "lost_tasks": state["lost"],
            "isolated_pdfs": state["isolated"],
            "stopped": state["stopped"],
            "estimated_cost_usd": round(state["spent"], 2),
            "wall_seconds": round(time.monotonic() - state["began"], 1),
        },
    )
    await results.commit.aio()
    return summary


def _container_lost_row(entry: dict[str, Any], message: str) -> dict[str, Any]:
    """The row of a PDF that was not read because its container was lost."""
    return {**entry, "doc_status": "container_lost", "container_error": message}


def _chunks(items: list[Any], size: int) -> Iterable[list[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _summarize_run(run_dir: Path, run: dict[str, Any] | None) -> dict[str, Any]:
    """Summarize every task the run has finished, with `run`, what the coordinator says of the run, and write the
    summary, and its violations, one JSON object a line."""
    import stress

    rows, task_violations, env, worker_seconds, cost = [], [], {}, 0.0, 0.0
    for path in sorted((run_dir / "tasks").glob("*.json")):
        record = json.loads(path.read_text())
        rows.extend(record["rows"])
        task_violations.extend({"task": record["task"], **each} for each in record.get("invariants", ()))
        env = record.get("env") or env
        worker_seconds += record.get("seconds", 0.0)
        cost += record.get("cost_usd", 0.0)
    found = stress.violations(rows) + task_violations
    with (run_dir / "violations.jsonl").open("w") as lines:
        lines.writelines(json.dumps(each) + "\n" for each in found)
    summary = stress.summarize(rows)
    summary["task_invariants"] = len(task_violations)
    summary["worker_seconds"] = round(worker_seconds, 1)
    summary["estimated_worker_cost_usd"] = round(cost, 2)
    summary["environment"] = env
    summary["run"] = run
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=1))
    return summary


@app.function(
    image=bench_image,
    volumes={str(DATASETS_ROOT): datasets_volume.with_mount_options(read_only=True), str(RESULTS): results},
    cpu=0.25,
    memory=2048,
    timeout=1800,
)
def summarize_run(run_id: str) -> dict[str, Any]:
    """Summarize a run again from what it has finished, as `run_benchmark` does when it ends."""
    run_dir = RESULTS / "runs" / run_id
    previous = run_dir / "summary.json"
    summary = _summarize_run(run_dir, json.loads(previous.read_text())["run"] if previous.exists() else None)
    results.commit()
    return summary


# Ingestion: see bench_archives.py.


def _write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as lines:
        lines.writelines(json.dumps(row) + "\n" for row in rows)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open() as lines:
        return [json.loads(line) for line in lines]


def _write_archive(
    folder: Path, entries: list[dict[str, Any]], shard_of: dict[str, str], shards: list[dict[str, Any]], source: Any
) -> None:
    """Record an ingested archive in `folder`: its PDFs, each with its shard; its shards; and its source, last, since a
    source says the archive is held whole."""
    for entry in entries:
        entry["shard"] = shard_of[entry["sha256"]]
    _write_jsonl(folder / "pdfs.jsonl", entries)
    _write_jsonl(folder / "shards.jsonl", shards)
    (folder / "source.json").write_text(json.dumps(source, indent=1))


@app.function(image=canary_image, volumes={str(DATASETS_ROOT): datasets_volume}, timeout=600)
def build_canaries() -> dict[str, Any]:
    """Ingest TESTS, the PDFs tests/pdfs.py builds, as it builds them now; the task that reads them."""
    import bench_canary

    work = Path(tempfile.mkdtemp(prefix="canaries-"))
    entries, sizes = [], {}
    for name, data in bench_canary.canaries():
        sha = hashlib.sha256(data).hexdigest()
        (work / f"{sha}.pdf").write_bytes(data)
        entry = {"member": bench_canary.member(name), "sha256": sha, "bytes": len(data)}
        entries.append(entry)
        sizes[sha] = len(data)
    shards, shard_of = pack(work, sizes, DATASETS_ROOT, f"{TESTS}/tests")
    shutil.rmtree(work, ignore_errors=True)
    (shard,) = shards
    pdfs = [entry | {"datasets": [TESTS]} for entry in entries]
    _write_archive(DATASETS_ROOT / "archives" / TESTS / "tests", entries, shard_of, shards, {"url": "tests/pdfs.py"})
    datasets_volume.commit()
    return {key: shard[key] for key in ("id", "path", "kind", "bytes")} | {"pdfs": pdfs}


def _unsafe_set(name: str) -> str | None:
    """The UNSAFE-DOCS set a ZIP member is in: the directory under corpora-pdf/; None for a directory entry."""
    parts = name.split("/")
    return parts[1] if len(parts) > 2 and not name.endswith("/") else None


@app.function(image=fetch_image, timeout=3600)
def discover_unsafe() -> list[dict[str, Any]]:
    """List UNSAFE-DOCS' corpora-pdf ZIPs, anonymously, and count from their central directories the files and bytes
    of each set every one holds; each one's key, size, ETag and sets."""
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
        for member in zip_entries(BUCKET + archive["key"], archive["bytes"]):
            if (name := _unsafe_set(member["name"])) is not None:
                counts = sets.setdefault(name, {"files": 0, "bytes": 0})
                counts["files"] += 1
                counts["bytes"] += member["bytes"]
        return {**archive, "sets": sets}

    with ThreadPoolExecutor(32) as pool:
        return list(pool.map(scan, archives))


def _ranged(archive: dict[str, Any], work: Path) -> tuple[dict[str, Any], Iterator[tuple[str, Any]]]:
    """What is fetched of a remote ZIP for the members of its `unsafe_set`, and each such member's name and a
    readable, fetched by byte range, 8 at a time, from the object its ETag names."""
    url, etag = archive["url"], archive["etag"]
    wanted = [
        member for member in zip_entries(url, archive["bytes"]) if _unsafe_set(member["name"]) == archive["unsafe_set"]
    ]
    source = {"url": url, "etag": etag, "zip_bytes": archive["bytes"], "members": len(wanted)}
    source["bytes"] = sum(member["compressed"] for member in wanted)

    def fetch(numbered: tuple[int, dict[str, Any]]) -> tuple[str, Path]:
        number, member = numbered
        path = work / f"member-{number}"
        fetch_member(url, etag, member, path)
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


def _unsafe_archives(dataset: Dataset, found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The archives of an UNSAFE-DOCS set: each ZIP that discover_unsafe found holding it, or those it is sampled
    from."""
    holding = {
        Path(each["key"]).stem.removeprefix("corpora-pdf-"): each
        for each in found
        if dataset.unsafe_set in each["sets"]
    }
    stems = dataset.unsafe_zips or tuple(holding)
    if not stems:
        raise ValueError(f"no UNSAFE-DOCS ZIP holds {dataset.unsafe_set}")
    if missing := [stem for stem in stems if stem not in holding]:
        raise ValueError(f"the UNSAFE-DOCS ZIPs {missing} hold no {dataset.unsafe_set}, or are gone")
    return [
        {
            "name": Path(holding[stem]["key"]).stem,
            "url": BUCKET + holding[stem]["key"],
            "bytes": holding[stem]["bytes"],
            "etag": holding[stem]["etag"],
            "unsafe_set": dataset.unsafe_set,
        }
        for stem in stems
    ]


@app.function(
    image=fetch_image,
    volumes={str(DATASETS_ROOT): datasets_volume},
    cpu=(1.0, 2.0),
    memory=2048,
    timeout=14400,  # a Stressful batch comes slowly
    retries=1,
    max_containers=20,
)
def ingest_archive(archive: dict[str, Any], dataset: str) -> dict[str, Any]:
    """Shard one of a dataset's archives: with `unsafe_set`, the members of that UNSAFE-DOCS set, each fetched alone
    from the ZIP; otherwise the whole archive, downloaded, and every member of it named with one of its `suffixes`
    (.pdf if it has none; every member if they are None) or starting with %PDF. An archive the dataset already holds
    from the same URL is left as it is."""
    name = archive["name"]
    folder = DATASETS_ROOT / "archives" / dataset / name
    datasets_volume.reload()
    if (folder / "source.json").exists() and json.loads((folder / "source.json").read_text())["url"] == archive["url"]:
        return {"dataset": dataset, "archive": name, "held": True}
    work = Path(tempfile.mkdtemp(prefix=f"{name}-"))
    path = work / "archive"
    if "unsafe_set" in archive:
        source, files = _ranged(archive, work)
    else:
        source = download(archive, path)
        files = archive_members(path, work, archive.get("templates", False))
    began = time.monotonic()
    suffixes = archive.get("suffixes", (".pdf",))
    entries, sizes = [], {}
    for member, data in files:
        readable = data
        if "unsafe_set" not in archive:
            head = data.read(5)
            if suffixes is not None and not member.lower().endswith(suffixes) and not head.startswith(b"%PDF"):
                continue
            readable = Prefixed(head, data)
        sha, size = store(readable, work)
        entries.append({"member": member, "sha256": sha, "bytes": size})
        sizes[sha] = size
    path.unlink(missing_ok=True)
    shards, shard_of = pack(work, sizes, DATASETS_ROOT, f"{dataset}/{name}")
    shutil.rmtree(work, ignore_errors=True)
    _write_archive(folder, entries, shard_of, shards, source)
    datasets_volume.commit()
    return {
        "dataset": dataset,
        "archive": name,
        "files": len(entries),
        "unique": len(sizes),
        "shards": len(shards),
        **source,
        "seconds": round(time.monotonic() - began, 1),
    }


# The canary: pdfguard's Linux internals, as Modal's gVisor runtime presents them, and the canary shard.


@app.function(image=canary_image, cpu=(1.0, 2.0), memory=(2048, 4096), timeout=900)
def canary_checks() -> dict[str, Any]:
    """The canary's checks, in a container like those that read PDFs."""
    import bench_canary

    return {"checks": bench_canary.checks(), "environment": _environment()}


@app.local_entrypoint()
def canary(out: str = "bench-results/canary.json") -> None:
    """Check pdfguard's Linux internals on Modal, then read the canary shard through the locked-down worker."""
    import bench_canary

    report = canary_checks.remote()
    task = build_canaries.remote()
    config = _default_config()
    default = run_shard.remote(task, config)
    tight = run_shard.remote(task, {**config, "timeout_s": 2.0})
    report["shard"] = bench_canary.expectations(default, tight)
    report["gallery_at_benchmark_limits"] = bench_canary.gallery_at_limits(default)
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
        raise SystemExit(f"the canary failed: see {out}")


@app.local_entrypoint()
def ingest(datasets: str | None = None) -> None:
    """Fetch and shard the PDFs of every dataset, or of those `--datasets` names, comma-separated. An archive the
    Volume holds already is not fetched again, and one that fails is printed and leaves the others to finish."""
    names = _dataset_names(datasets)
    found = discover_unsafe.remote() if any(DATASETS[name].unsafe_set for name in names) else []
    archives, owners = [], []
    for name in names:
        dataset = DATASETS[name]
        if name == TESTS:
            print(json.dumps({key: build_canaries.remote()[key] for key in ("id", "bytes")}))
        for archive in _unsafe_archives(dataset, found) if dataset.unsafe_set else dataset.archives:
            archives.append(archive)
            owners.append(name)
    for outcome in ingest_archive.map(archives, owners, return_exceptions=True):
        print(outcome if isinstance(outcome, BaseException) else json.dumps(outcome))


@app.local_entrypoint()
def bench(
    run_id: str,
    datasets: str | None = None,
    failed_in: str | None = None,
    max_shards: int = 0,
    long_edge: int | None = None,
    timeout_s: float | None = None,
    memory_mib: int | None = None,
    spare_workers: int | None = None,
    single_use_containers: bool = False,
    budget_usd: float = 10.0,
    cycle_cap_usd: float = 25.0,
) -> None:
    """Read every page of every PDF of every dataset, or of those `--datasets` names, comma-separated: all of them,
    only those that lost a worker or broke an invariant in the run `--failed-in` names, or those of `--max-shards`
    of their shards. The long edge and the limits are stress.Config's unless given."""
    given = {"long_edge": long_edge, "timeout_s": timeout_s, "memory_mib": memory_mib, "spare_workers": spare_workers}
    config = _default_config() | {key: value for key, value in given.items() if value is not None}
    names = _dataset_names(datasets)
    summary = run_benchmark.remote(
        run_id, names, failed_in, config, max_shards, budget_usd, cycle_cap_usd, single_use_containers
    )
    print(json.dumps({"run": summary["run"], "total": summary["total"], "invariants": summary["invariants"]}, indent=1))


@app.local_entrypoint()
def report(run_id: str, out: str = "bench-results") -> None:
    """Copy a run's summary and violations to `out`/<run id>/, for scripts/modal_report.py."""
    folder = Path(out) / run_id
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("summary.json", "violations.jsonl"):
        data = b"".join(results.read_file(f"runs/{run_id}/{name}"))
        (folder / name).write_bytes(data)
        print(f"wrote {folder / name} ({len(data):,} bytes)")
    print(f"to see every run copied to {out}: uv run --group bench scripts/modal_report.py {out}")
