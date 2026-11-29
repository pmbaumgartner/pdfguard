"""Write an HTML page of the Modal stress benchmark's runs, from the summaries `modal_bench.py::report` copied: each
run, and the outcomes of each dataset it read. The page is modal_report.html.j2, filled in with them.

    uv run --group bench modal billing summary --json > bench-results/billing.json  # optional
    uv run --group bench scripts/modal_report.py [bench-results]

Reads <folder>/<run id>/summary.json for every run there, and <folder>/billing.json if it is there, and writes
<folder>/report.html. Every number on the page comes from them.
"""

import json
import sys
from pathlib import Path
from typing import Any

import jinja2
import stress
from bench_datasets import DATASETS


def percent(part: float, whole: float) -> str:
    if not whole:
        return "\N{EN DASH}"
    return "100%" if part == whole else f"{min(100 * part / whole, 99.99):.2f}%"


def counts(total: dict[str, Any]) -> dict[str, int]:
    """What a row of the tables shows, from a summary's `total` or one of its `by_dataset` entries."""
    recovery = total["recovery"]
    return {
        "documents": total["documents"],
        "opened": total["doc_status"].get("read", 0),
        "tried": total["render_ok"] + sum(total["render_errors"].values()),
        "rendered": total["render_ok"],
        "lost": sum(total["render_errors"].get(name, 0) for name in stress.WORKER_LOST),
        "recovered": sum(value for key, value in recovery.items() if key.startswith("recovered")),
        "recoveries": sum(recovery.values()),
        "violations": total["invariants"],
        "containers": total["containers_lost"],
        "unread": total["unread_budget"],
    }


def limits(settings: dict[str, Any]) -> str:
    config = settings["config"]
    text = f"{config['timeout_s']:g} s, {config['memory_mib']:,} MiB"
    if config.get("spare_workers"):
        text += f", {config['spare_workers']} spare"
    if settings.get("single_use"):
        text += ", a container per shard"
    return text


def read(settings: dict[str, Any]) -> str:
    """What a run read: how many datasets, and whether only what failed in another run, or only some shards."""
    names = settings["datasets"]
    text = f"{len(names)} dataset{'s' if len(names) != 1 else ''}"
    if settings.get("failed_in"):
        text += f", what failed in {settings['failed_in']}"
    if settings.get("max_shards"):
        text += f", {settings['max_shards']} shards"
    return text


def run(summary: dict[str, Any]) -> dict[str, Any]:
    """What the page shows of one run; its datasets in the order of DATASETS."""
    about = summary["run"]
    order = {name: index for index, name in enumerate(DATASETS)}
    by_dataset = sorted(summary["by_dataset"].items(), key=lambda each: order.get(each[0], len(order)))
    return {
        "id": about["run_id"],
        "read": read(about["settings"]),
        "limits": limits(about["settings"]),
        "total": counts(summary["total"]),
        "task_invariants": summary["task_invariants"],
        "minutes": about["wall_seconds"] / 60,
        "cost_usd": about["estimated_cost_usd"],
        "datasets": [
            {
                "name": name,
                "description": DATASETS[name].description if name in DATASETS else "",
                "total": counts(total),
            }
            for name, total in by_dataset
        ],
    }


def page(summaries: list[dict[str, Any]], billing: dict[str, Any] | None) -> str:
    runs = [run(summary) for summary in summaries]
    totals = {key: sum(each["total"][key] for each in runs) for key in ("documents", "rendered", "containers")}
    totals["violations"] = sum(each["total"]["violations"] + each["task_invariants"] for each in runs)
    environment = jinja2.Environment(
        loader=jinja2.FileSystemLoader(Path(__file__).parent), autoescape=True, undefined=jinja2.StrictUndefined
    )
    environment.filters["number"] = lambda value: f"{value:,.0f}"
    template = environment.get_template("modal_report.html.j2")
    return template.render(
        runs=runs, totals=totals, billing=billing, environment=summaries[0]["environment"], percent=percent
    )


def main() -> None:
    folder = Path(sys.argv[1] if len(sys.argv) > 1 else "bench-results")
    summaries = [json.loads(path.read_text()) for path in sorted(folder.glob("*/summary.json"))]
    if not summaries:
        sys.exit(f"no <run id>/summary.json in {folder}")
    billing_path = folder / "billing.json"
    billing = json.loads(billing_path.read_text()) if billing_path.exists() else None
    out = folder / "report.html"
    out.write_text(page(summaries, billing))
    print(f"wrote {out} from {len(summaries)} runs")


if __name__ == "__main__":
    main()
