# Benchmarks

Two ways to put pdfguard through many PDFs and check that it keeps its guarantees:

- `stress.py` reads PDFs you already have, on your own machine.
- `modal_bench.py` has `stress.py` read public datasets of broken, hostile and unusual PDFs on [Modal](https://modal.com). No PDF
  ever reaches your machine: Modal containers fetch the datasets from their sources, and other containers read them.
  Only summaries and results come back.

A **benchmark** here is a stress run of pdfguard over the datasets, timed and costed. It records what happened to each
PDF (read, lost a worker, broke an invariant), not how fast pdfguard is.

The containers that read PDFs are locked down. `block_network=True` drops all their outbound traffic.
`restrict_modal_access=True` keeps them from reaching Modal resources, calling other Functions, or using Modal's
internal APIs. The datasets are mounted read-only. A coordinator outside them writes the results.

## What a benchmark checks

`stress.py` opens each document and reads its outline. Then it renders each page and reads its text, each in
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

The same checks run on your own machine: see [Locally](#locally).

## On Modal

### What you need

- The `bench` dependency group: `uv sync --group bench`.
- A Modal account. Sign in with `uv run --group bench modal setup`, and check which workspace you're in with
  `uv run --group bench modal token info`. Where no browser can open, set `MODAL_TOKEN_ID` and
  `MODAL_TOKEN_SECRET` instead.

Everything goes in your workspace's default environment, `main`, unless you pass `--env` to each command or set
`MODAL_ENVIRONMENT`. The Volumes are looked up in the environment a run is in, so use the same one throughout.

The scripts create an app named `pdfguard-stress`, and two Volumes:

- `pdfguard-datasets` holds the PDFs, packed unparsed into tar shards.
- `pdfguard-results` holds every run's rows and summaries.

Both are kept between runs. `uv run --group bench modal volume ls pdfguard-results runs` lists the runs.

The containers install pdfguard from your checkout. A run reads PDFs with your working tree as it is, uncommitted
changes included.

### The datasets

`DATASETS` in `bench_datasets.py` lists every dataset the benchmark reads, with what it is and where its PDFs come
from:

- pdfguard's own test PDFs, as `tests/pdfs.py` builds them (`pdfguard-tests`);
- the PDF Association's Stressful PDF Corpus (`stressful`);
- the sets of UNSAFE-DOCS, Digital Corpora's CC-MAIN-2021-31-UNSAFE (`unsafe-docs-*`), two of them sampled;
- four ZIPs each of Govdocs1 and of SafeDocs' Common Crawl PDFs;
- PDF readers' own test files (PDFium, veraPDF, pdf.js, qpdf, poppler, pdfcpu, PyMuPDF, PDFBox, pikepdf,
  pdfminer.six, py-pdf, the PDF Association's PDF 2.0 examples) and eleven OSS-Fuzz corpora.

Every source is pinned: a commit for a repository, a SHA-512 for each Stressful batch, a size and MD5 for each
OSS-Fuzz corpus, a key and size for each Govdocs1 and SafeDocs ZIP, and a ZIP name for each sampled UNSAFE-DOCS set.
An archive that no longer matches its pin fails its ingest and leaves the others to finish. OSS-Fuzz uploads each
corpus again every day, mostly with the same bytes. Once they change, update the pin. Each dataset has its own terms
of use: read them before you ingest it.

The UNSAFE-DOCS sets are found by listing their S3 bucket, and only the ZIP members of the set wanted are fetched, by
byte range.

A PDF that several datasets hold is read once in a run, and counted in each of them. The run's own total counts it
once.

### Running

Run from the repository root. Start by checking pdfguard's Linux internals on Modal and reading pdfguard's test PDFs:

```sh
uv run --group bench modal run scripts/modal_bench.py::canary
```

Then ingest the datasets, read a few shards of them, and read all of them:

```sh
uv run --group bench modal run --detach scripts/modal_bench.py::ingest
uv run --group bench modal run scripts/modal_bench.py::bench --run-id smoke --max-shards 5
uv run --group bench modal run --detach scripts/modal_bench.py::bench --run-id everything
```

`ingest` and `bench` take `--datasets`, a comma-separated list of dataset names, to work on only those. Running
`ingest` again fetches only what the Volume doesn't hold yet. `--max-shards` spreads the shards it reads over the
datasets.

`--detach` keeps a run going after your terminal closes. To follow it, find its app ID, then stream its logs
or stop it:

```sh
uv run --group bench modal app list
uv run --group bench modal app logs <app id> -f
uv run --group bench modal app stop <app id>
```

A stopped run keeps the rows it has written. Running `bench` again with the same `--run-id` reads the rest of what it
planned when it started.

`bench` takes the limits each call is held to: `--timeout-s` (10), `--memory-mib` (1024) and `--long-edge`
(512 px), and `--spare-workers` (0). Each PDF also has a **time budget**, `doc_budget_s` in `stress.py` (900 s): pages
left when it runs out are not read, and are counted as unread. To check a change quickly, read only the PDFs that lost a worker or broke an
invariant in an earlier run, under a new run id:

```sh
uv run --group bench modal run scripts/modal_bench.py::bench --run-id my-change --failed-in everything
```

### Spending

A run's coordinator hands out **tasks**, each a shard of the Volume and the PDFs to read from it. Every run stops
handing out tasks in two cases:

- its estimate of what its workers have cost, held to its **spending budget**, passes `--budget-usd` (10);
- your workspace's metered cost for the month passes `--cycle-cap-usd` (25).

The estimate uses Modal's Starter plan rates, `CPU_RATE` and `MEMORY_RATE` in `modal_bench.py`. If your plan's
rates differ, `uv run --group bench modal billing rates` shows them, and you can update the two constants. The cap
on the month's cost needs to read your workspace's billing. Where your role can't, only `--budget-usd` applies.
A run with `--max-shards` shows what reading the datasets costs before you read all of them.

These limits are the scripts' own. For a hard limit across everything in the workspace, set a workspace budget on
Modal's Usage & Billing settings page.

The Volumes are billed for what they store, from a daily snapshot. Modal's pricing page has the rates. Data you
delete may still be billed for up to four days.

### Cleaning up

```sh
uv run --group bench modal volume delete pdfguard-datasets
uv run --group bench modal volume delete pdfguard-results
```

Deleting `pdfguard-datasets` means the next ingest downloads everything again.

### Results

`report` copies a run's summary and its violations to `bench-results/<run id>/`, which git ignores:

```sh
uv run --group bench modal run scripts/modal_bench.py::report --run-id everything
```

`modal_report.py` makes one HTML page of every run copied there: each run, and the outcomes of each dataset it read.
It also adds your month's Modal bill if you save it first:

```sh
uv run --group bench modal billing summary --json > bench-results/billing.json
uv run --group bench scripts/modal_report.py
```

## Locally

`stress.py` reads the PDFs you give it and every `*.pdf` under the directories you give it, one at a time. It
prints a JSON row for each document, then, on standard error, a summary of them all, with each file or directory
you gave as a dataset:

```sh
uv run scripts/stress.py DIRECTORY_OR_PDF...
```

It takes `--long-edge`, `--timeout-s`, `--memory-mib` and `--spare-workers`, which default to what `bench` reads
with.

It runs on your machine, so give it only PDFs you would open there anyway.
