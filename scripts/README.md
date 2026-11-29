# Benchmarks

Two ways to put pdfguard through many PDFs and check that it keeps its guarantees:

- `soak.py` reads PDFs you already have, on your own machine.
- `modal_bench.py` reads public corpora of broken, hostile and unusual PDFs on [Modal](https://modal.com). No PDF
  ever reaches your machine: Modal containers fetch the corpora from their sources, and other containers read them.
  Only summaries and results come back.

The containers that read PDFs are locked down. `block_network=True` drops all their outbound traffic.
`restrict_modal_access=True` keeps them from reaching Modal resources, calling other Functions, or using Modal's
internal APIs. The corpus is mounted read-only. A coordinator outside them writes the results.

## What a benchmark checks

`modal_soak_core.py` opens each document and reads its outline. Then it renders each page and reads its text, each in
a call of its own. A render that loses its worker is tried again smaller, with `partial=True`.

A document that can't be read is not a failure. An **invariant** is a guarantee pdfguard makes, and a run reports
every document that broke one:

| invariant | broken when |
|---|---|
| `unexpected_exception` | a call raises anything but `PdfError` or `OSError` |
| `timeout_overshoot` | a call ends more than 2 s past its time limit |
| `bitmap_size_mismatch`, `incomplete_bitmap` | a complete bitmap is missing pixels |
| `partial_all_white` | a partial bitmap is blank |
| `pdfium_loaded` | the calling process has loaded PDFium |
| `leaked_workers`, `leaked_shm` | a closed document left a worker or a shared memory segment behind |
| `caller_rss_drift` | the calling process's memory grew by more than 256 MiB over a run |

The same checks run locally: `uv run --group bench python scripts/modal_soak_core.py PDF...`.

## On Modal

### What you need

- The `bench` dependency group: `uv sync --group bench`.
- A Modal account. Sign in with `uv run --group bench modal setup`, and check which workspace you're in with
  `uv run --group bench modal token info`. Where no browser can open, set `MODAL_TOKEN_ID` and
  `MODAL_TOKEN_SECRET` instead.

Everything goes in your workspace's default environment, `main`, unless you pass `--env` to each command or set
`MODAL_ENVIRONMENT`. The Volumes are looked up in the environment a run is in, so use the same one throughout.

The scripts create an app named `pdfguard-stress`, and two Volumes:

- `pdfguard-corpora` holds the PDFs, packed unparsed into tar shards.
- `pdfguard-results` holds every run's rows and summaries.

Both are kept between runs. `uv run --group bench modal volume ls pdfguard-results runs` lists the runs.

The containers install pdfguard from your checkout. A run reads PDFs with your working tree as it is, uncommitted
changes included.

### The stages

Each stage leaves out the PDFs an earlier stage already read. Every source is pinned:

- a commit for a repository;
- a SHA-512 for each Stressful batch;
- a size and MD5 for each OSS-Fuzz corpus;
- a key and size for each Govdocs1 and SafeDocs ZIP;
- a ZIP name for each UNSAFE-DOCS set that stage 4 samples.

A source that no longer matches its pin fails its ingest and leaves the other sources to finish. OSS-Fuzz uploads
each corpus again every day, mostly with the same bytes. Once they change, update the pin.

| stage | ingest with | what it reads |
|---|---|---|
| `stage1` | `ingest_stage1` | the PDF Association's Stressful PDF Corpus, all six batches, and the PDFs `tests/pdfs.py` builds |
| `stage2` | `ingest_stage2` | the afl-cmin sets of UNSAFE-DOCS (Digital Corpora's CC-MAIN-2021-31-UNSAFE) |
| `stage2b` | `ingest_stage2b` | four ZIPs each of Govdocs1 and of SafeDocs' Common Crawl PDFs |
| `stage3` | `ingest_stage3` | PDF readers' own test files (PDFium, veraPDF, pdf.js, qpdf, poppler) and three OSS-Fuzz corpora |
| `stage4` | `ingest_stage4` | the rest of UNSAFE-DOCS, eight more OSS-Fuzz corpora, PDFium's pixel tests, and seven more projects' test files |
| `hard` | `hard_set` | every PDF any earlier run lost a worker on or broke an invariant with |

`STAGE*` in `modal_bench.py` lists every source with its URL and pin. The UNSAFE-DOCS sets are found by listing their S3
bucket. Only the ZIP members in the wanted sets are fetched, by byte range. Running an ingest again fetches only
what the Volume doesn't hold yet. Each corpus has its own terms of use: read them before you ingest it.

### Running

Run from the repository root. Start by checking pdfguard's Linux internals on Modal and reading the canary shard:

```sh
uv run --group bench modal run scripts/modal_bench.py::canary
```

Then ingest a stage, read a few shards of it, and read all of it:

```sh
uv run --group bench modal run --detach scripts/modal_bench.py::ingest_stage1
uv run --group bench modal run scripts/modal_bench.py::bench --run-id stage1-smoke --stage stage1 --max-shards 5
uv run --group bench modal run --detach scripts/modal_bench.py::bench --run-id stage1 --stage stage1
```

`--detach` keeps a run going after your terminal closes. To follow it, find its app ID, then stream its logs
or stop it:

```sh
uv run --group bench modal app list
uv run --group bench modal app logs <app id> -f
uv run --group bench modal app stop <app id>
```

A stopped run keeps the rows it has written. Running `bench` again with the same `--run-id` reads the rest.

`bench` takes the limits each call is held to: `--timeout-s` (10), `--memory-mib` (1024) and `--long-edge`
(512 px), and `--spare-workers` (0). To compare a change, read the same stage, or the hard set, under a new run id:

```sh
uv run --group bench modal run scripts/modal_bench.py::hard_set
uv run --group bench modal run scripts/modal_bench.py::bench --run-id hard-my-change --stage hard
```

### Spending

Every run stops handing out shards in two cases:

- its estimate of what its workers have cost passes `--budget-usd` (10);
- your workspace's metered cost for the month passes `--cycle-cap-usd` (25).

The estimate uses Modal's Starter plan rates, `CPU_RATE` and `MEMORY_RATE` in `modal_bench.py`. If your plan's
rates differ, `uv run --group bench modal billing rates` shows them, and you can update the two constants. The cap
on the month's cost needs to read your workspace's billing. Where your role can't, only `--budget-usd` applies.
Smoke runs with `--max-shards` show what a stage costs before you read all of it.

These limits are the scripts' own. For a hard limit across everything in the workspace, set a workspace budget on
Modal's Usage & Billing settings page.

The Volumes are billed for what they store, from a daily snapshot. Modal's pricing page has the rates. Data you
delete may still be billed for up to four days.

### Cleaning up

```sh
uv run --group bench modal volume delete pdfguard-corpora
uv run --group bench modal volume delete pdfguard-results
```

Deleting `pdfguard-corpora` means the next ingest downloads everything again.

### Results

`report` copies a run's summary and its violations to `bench-results/<run id>/`, which git ignores, and prints its
tables:

```sh
uv run --group bench modal run scripts/modal_bench.py::report --run-id stage1
```

`modal_report.py` makes one HTML page of every run copied there, leaving out the `-smoke` runs. It also adds your
month's Modal bill if you save it first:

```sh
uv run --group bench modal billing summary --json > bench-results/billing.json
python3 scripts/modal_report.py
```

## Locally

`soak.py` reads the PDFs under the files and directories you give it, and prints one JSON object of what happened:

```sh
uv run scripts/soak.py DIRECTORY_OR_PDF... --jobs 4
```

It runs on your machine, so give it only PDFs you would open there anyway.
