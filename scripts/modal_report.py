"""Write an HTML page of the Modal stress benchmark's runs, from the summaries `modal_bench.py::report` copied.

    uv run --group bench modal billing summary --json > bench-results/billing.json  # optional
    python3 scripts/modal_report.py [bench-results]

Reads <folder>/<run id>/summary.json for every run but those whose id ends in -smoke, and <folder>/billing.json if
it is there, and writes <folder>/report.html. Every number on the page comes from them.
"""

import json
import sys
from html import escape
from pathlib import Path

STAGES = {
    "stage1": "Stressful PDF Corpus, all six batches, and the canaries",
    "stage2": "UNSAFE-DOCS afl-cmin sets",
    "stage2b": "a random draw of Govdocs1 and SafeDocs ZIPs",
    "stage3": "PDF readers' own test files and OSS-Fuzz corpora",
    "stage4": "the rest of UNSAFE-DOCS, more OSS-Fuzz corpora and more readers' test files",
    "hard": "every PDF an earlier run lost a worker on or broke an invariant with",
}
CORPORA = {
    "stressful": "PDF Association Stressful PDF Corpus (35 issue trackers)",
    "canaries": "pdfguard's test PDFs",
    "common-crawl-cmin": "UNSAFE-DOCS afl-cmin set from Common Crawl",
    "govdocs-cmin": "UNSAFE-DOCS afl-cmin set from Govdocs1",
    "govdocs1": "Govdocs1, 4 random ZIPs",
    "safedocs": "SafeDocs untruncated Common Crawl, 4 random ZIPs",
    "pdfium": "PDFium testing/, with its .in templates built",
    "verapdf": "veraPDF corpus (PDF/A and PDF/UA cases)",
    "pdfjs": "pdf.js test/pdfs",
    "qpdf": "qpdf test files and fuzz regressions",
    "poppler-test": "poppler test repository",
    "fuzz-poppler": "OSS-Fuzz corpus, poppler_pdf_fuzzer",
    "fuzz-mupdf": "OSS-Fuzz corpus, mupdf_pdf_fuzzer",
    "fuzz-xpdf": "OSS-Fuzz corpus, xpdf_fuzz_pdfload",
    "unsafe": "UNSAFE-DOCS evaluation and hackathon sets",
    "fuzz-poppler-file": "OSS-Fuzz corpus, poppler_pdf_file_fuzzer",
    "fuzz-poppler-draw": "OSS-Fuzz corpus, poppler_pdf_draw_fuzzer",
    "fuzz-poppler-qt": "OSS-Fuzz corpus, poppler_qt_pdf_fuzzer",
    "fuzz-poppler-annot": "OSS-Fuzz corpus, poppler_annot_fuzzer",
    "fuzz-poppler-label": "OSS-Fuzz corpus, poppler_page_label_fuzzer",
    "fuzz-poppler-doc": "OSS-Fuzz corpus, poppler_doc_fuzzer",
    "fuzz-pdfminer-page": "OSS-Fuzz corpus, pdfminersix_page_extraction_fuzzer",
    "fuzz-pdfminer-text": "OSS-Fuzz corpus, pdfminersix_extract_text_fuzzer",
    "pdfium-tests": "PDFium's pixel tests' PDFs",
    "pdfcpu": "pdfcpu test files",
    "pymupdf": "PyMuPDF test files",
    "pdfbox": "Apache PDFBox test files",
    "pikepdf": "pikepdf test files",
    "pdfminer": "pdfminer.six test files",
    "py-pdf-samples": "py-pdf sample files",
    "pdf20examples": "PDF Association PDF 2.0 examples",
}
LOST = ("TimedOut", "MemoryExceeded", "Crashed")  # a render whose worker was lost and replaced

STYLE = """
:root {
  color-scheme: light dark;
  --surface: light-dark(#ffffff, #191919);
  --raised: light-dark(#f6f6f6, #222222);
  --rule: light-dark(#e2e2e2, #383838);
  --text: light-dark(#191919, #efefef);
  --muted: light-dark(#666666, #9c9c9c);
  --good: light-dark(#006c10, #0aac23);
  --serious: light-dark(#b4321f, #f18a59);
  font: 15px/1.5 system-ui, sans-serif;
  background: var(--surface);
  color: var(--text);
}
body { max-width: 76rem; margin: 0 auto; padding: 2rem 1.25rem 4rem; }
h1 { font-size: 1.6rem; margin: 0 0 .25rem; }
h2 { font-size: 1.15rem; margin: 2.5rem 0 .5rem; }
p, li { max-width: 70ch; }
.muted, caption, .note { color: var(--muted); }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(11rem, 1fr)); gap: .75rem; margin: 1.5rem 0; }
.tile { background: var(--raised); border-radius: 8px; padding: .75rem 1rem; }
.tile b { display: block; font-size: 1.6rem; font-variant-numeric: tabular-nums; }
.tile > span { color: var(--muted); font-size: .85rem; }
.ok { color: var(--good); }
.bad { color: var(--serious); }
.table-wrapper { overflow: auto; max-inline-size: 100%; }
table { border-collapse: separate; border-spacing: 0; font-variant-numeric: tabular-nums; white-space: nowrap; }
caption { text-align: start; padding-block-end: .4rem; font-size: .85rem; }
th, td { padding: .35rem .7rem; border-block-end: 1px solid var(--rule); text-align: end; }
th:first-child, .text { text-align: start; }
thead th { font-weight: 600; font-size: .85rem; color: var(--muted); vertical-align: bottom; white-space: normal; }
tbody th { position: sticky; inset-inline-start: 0; background: var(--surface); font-weight: 600; text-align: start; }
tbody tr.stage th { position: static; padding-block-start: 1.1rem; font-weight: 600; color: var(--muted); }
tbody th small { display: block; font-weight: 400; color: var(--muted); }
code { font-size: .9em; }
"""


def number(value: float) -> str:
    return f"{value:,.0f}"


def percent(part: float, whole: float) -> str:
    if not whole:
        return "&ndash;"
    share = 100 * part / whole
    return "100%" if part == whole else f"{min(share, 99.99):.2f}%"


def counts(total: dict) -> dict:
    """What a row of the tables shows, from a summary's `total` or one of its `by_corpus` entries."""
    errors = sum(total["render_errors"].values())
    recovery = total["recovery"]
    return {
        "documents": total["documents"],
        "opened": total["doc_status"].get("read", 0),
        "tried": total["render_ok"] + errors,
        "rendered": total["render_ok"],
        "lost": sum(total["render_errors"].get(name, 0) for name in LOST),
        "recovered": sum(value for key, value in recovery.items() if key.startswith("recovered")),
        "recoveries": sum(recovery.values()),
        "violations": total["invariants"],
        "containers": total["container_failures"],
        "unread": total["unread_budget"],
    }


def cells(row: dict) -> str:
    recovered = f"{row['recovered']} of {row['recoveries']}" if row["recoveries"] else "&ndash;"
    violations = row["violations"]
    mark = '<span class="ok">✓ 0</span>' if violations == 0 else f'<span class="bad">✗ {number(violations)}</span>'
    return "".join(
        f"<td>{value}</td>"
        for value in (
            number(row["documents"]),
            percent(row["opened"], row["documents"]),
            number(row["rendered"]),
            percent(row["rendered"], row["tried"]),
            number(row["lost"]),
            recovered,
            mark,
        )
    )


HEADS = "".join(
    f'<th scope="col">{name}</th>'
    for name in (
        "documents",
        "opened",
        "pages rendered",
        "render ok",
        '<abbr title="renders whose worker timed out or ran out of memory, and was replaced">lost workers</abbr>',
        "recovered at 256 px",
        "contract violations",
    )
)


def limits(settings: dict) -> str:
    config = settings["config"]
    text = f"{config['timeout_s']:g} s, {config['memory_mib']:,} MiB"
    if config.get("spare_workers"):
        text += f", {config['spare_workers']} spare"
    if settings.get("single_use"):
        text += ", a container per shard"
    return text


def load(folder: Path) -> list[dict]:
    summaries = []
    for path in sorted(folder.glob("*/summary.json")):
        summary = json.loads(path.read_text())
        if summary["run"]["run_id"].endswith("-smoke"):
            continue
        summaries.append(summary)
    order = list(STAGES)

    def rank(stage: str) -> int:
        return order.index(stage) if stage in order else len(order)

    summaries.sort(
        key=lambda s: (rank(s["run"]["settings"]["stage"]), "tight" in s["run"]["run_id"], s["run"]["run_id"])
    )
    return summaries


def page(summaries: list[dict], billing: dict | None) -> str:
    default = [s for s in summaries if s["run"]["settings"]["config"]["timeout_s"] == 10]
    totals = [counts(s["total"]) for s in summaries]
    documents = sum(row["documents"] for row in totals)
    pages = sum(row["rendered"] for row in totals)
    violations = sum(row["violations"] for row in totals) + sum(s["shard_invariants"] for s in summaries)
    containers = sum(row["containers"] for row in totals)
    unique = sum(s["total"]["documents"] for s in default)
    environment = summaries[0]["environment"]

    tiles = [
        (number(unique), "different files read"),
        (number(documents), f"document reads over {len(summaries)} runs"),
        (number(pages), "pages rendered"),
        (
            '<span class="ok">✓ 0</span>' if violations == 0 else f'<span class="bad">✗ {violations}</span>',
            "contract violations",
        ),
        (number(containers), "containers lost"),
    ]
    if billing:
        tiles.append(
            (
                f"${float(billing['metered_cost']):.2f}",
                f"metered by Modal this month, ${float(billing['billed_cost']):.2f} billed",
            )
        )

    def stage_row(stage: str, columns: int) -> str:
        return f'<tr class="stage"><th colspan="{columns}" scope="rowgroup">{escape(stage)}: {escape(STAGES.get(stage, ""))}</th></tr>'

    runs, corpora, shown = [], [], set()
    for s in summaries:
        run = s["run"]
        stage = run["settings"]["stage"]
        if stage not in shown:
            shown.add(stage)
            runs.append(stage_row(stage, 11))
        runs.append(
            f'<tr><th scope="row">{escape(run["run_id"])}</th><td class="text">{escape(limits(run["settings"]))}</td>'
            f"{cells(counts(s['total']))}<td>{run['wall_seconds'] / 60:.0f} min</td>"
            f"<td>${run['estimated_cost_usd']:.2f}</td></tr>"
        )
    for s in default:
        corpora.append(stage_row(s["run"]["settings"]["stage"], 8))
        for name, total in s["by_corpus"].items():
            corpora.append(
                f'<tr><th scope="row">{escape(name)}<small>{escape(CORPORA.get(name, ""))}</small></th>'
                f"{cells(counts(total))}</tr>"
            )

    unread = [(s["run"]["run_id"], s["total"]["unread_budget"]) for s in summaries if s["total"]["unread_budget"]]
    notes = []
    if unread:
        listed = "; ".join(f"{escape(run_id)} {number(count)}" for run_id, count in unread)
        notes.append(f"Pages past a document's time budget are not read, and not counted above: {listed}.")
    note_html = "".join(f'<p class="note">{note}</p>' for note in notes)

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>pdfguard stress benchmark on Modal</title>
<style>{STYLE}</style>
</head>
<body>
<h1>pdfguard stress benchmark on Modal</h1>
<p class="muted">Every page of every PDF in public stress, fuzzing and real-world corpora, read through pdfguard in
locked-down Modal containers (no network, no Modal access, corpus mounted read-only;
{escape(str(environment.get("cpus")))} CPUs, kernel {escape(str(environment.get("kernel")))}), so that no hostile file
reached a local machine.</p>

<div class="tiles">{"".join(f"<div class='tile'><b>{value}</b><span>{label}</span></div>" for value, label in tiles)}</div>

<p>A <b>contract violation</b> is any call that raised something pdfguard does not document, ran past its time
limit by more than the allowed margin, or returned a wrong bitmap; or any document that left a worker, a
shared-memory segment or PDFium behind in the caller. A <b>lost worker</b> is the documented outcome of a page that
times out, runs out of memory or crashes PDFium: the call raises, and the next call gets a new worker. Each such page
is tried again smaller, with <code>partial=True</code>.</p>

<h2 id="runs-heading">Runs</h2>
<div class="table-wrapper" tabindex="0" role="region" aria-labelledby="runs-caption">
<table>
<caption id="runs-caption">Each run, with its limits per call. Cost is the coordinator's estimate of worker
time.</caption>
<thead><tr><th scope="col">run</th><th scope="col" class="text">limits</th>{HEADS}<th scope="col">wall time</th><th scope="col">est. cost</th></tr></thead>
<tbody>{"".join(runs)}</tbody>
</table>
</div>
{note_html}

<h2>By corpus, at the default limits</h2>
<div class="table-wrapper" tabindex="0" role="region" aria-labelledby="corpora-caption">
<table>
<caption id="corpora-caption">Each stage's corpora (10 s, 1,024 MiB). A PDF an earlier stage read is not read
again.</caption>
<thead><tr><th scope="col">corpus</th>{HEADS}</tr></thead>
<tbody>{"".join(corpora)}</tbody>
</table>
</div>

<p class="muted">Generated by <code>scripts/modal_report.py</code>.</p>
</body>
</html>
"""


def main() -> None:
    folder = Path(sys.argv[1] if len(sys.argv) > 1 else "bench-results")
    summaries = load(folder)
    if not summaries:
        sys.exit(f"no <run id>/summary.json in {folder}")
    billing_path = folder / "billing.json"
    billing = json.loads(billing_path.read_text()) if billing_path.exists() else None
    out = folder / "report.html"
    out.write_text(page(summaries, billing))
    print(f"wrote {out} from {len(summaries)} runs")


if __name__ == "__main__":
    main()
