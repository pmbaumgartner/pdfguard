"""Spike only: tables from spike_census.py's output.

    uv run python scripts/spike_report.py CENSUS.jsonl... [--top 15]

For each census: how many pages a render or a text call would have failed at a
few settings of the limits, which step used the limit up, what the steps cost,
and the most expensive pages.
"""

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

GRID = [(10.0, 1024), (10.0, 512), (10.0, 256), (2.0, 1024), (2.0, 256), (1.0, 256)]  # timeout_s, memory_mib
CENSUS_LIMITS = (30.0, 2560)


def cost(step: dict[str, Any] | None) -> tuple[float, int] | None:
    """A step's seconds and peak MiB; a step the census itself stopped counts as its limits."""
    if step is None or "error" in step:
        return None
    if "stopped" in step:
        return (
            (CENSUS_LIMITS[0], step["peak"]) if step["stopped"] == "timeout" else (step["wall"], CENSUS_LIMITS[1] + 1)
        )
    return step["wall"], step["peak"]


def verdict(row: dict[str, Any], call: str, timeout_s: float, memory_mib: int) -> str:
    """What pdfguard's call would have come to: "ok", or the limit and the step that passed it."""
    seconds = 0.0
    for name in ("load", call):
        step = row.get(name)
        if step is not None and step.get("stopped") == "crash":
            return f"crash/{name}"
        spent = cost(step)
        if spent is None:
            return "ok" if step is None else "error"
        seconds += spent[0]
        if spent[1] > memory_mib:
            return f"memory/{name}"
        if seconds > timeout_s:
            return f"timeout/{name}"
    return "ok"


def quantiles(values: list[float]) -> str:
    if not values:
        return "-"
    ordered = sorted(values)
    picks = [ordered[min(len(ordered) - 1, int(len(ordered) * q))] for q in (0.5, 0.9, 0.99, 0.999)]
    return " / ".join(f"{value:.3g}" for value in [*picks, ordered[-1]])


def report(path: Path, top: int) -> None:
    rows = [json.loads(line) for line in path.open()]
    documents = [row for row in rows if "open" in row]
    pages = [row for row in rows if "page" in row]
    unopened = Counter(
        row["open"].get("stopped") or row["open"].get("error", "?").split(":")[0]
        for row in documents
        if "pages" not in row["open"]
    )
    print(f"\n## {path.stem}: {len(documents)} documents, {len(pages)} pages measured")
    print(f"not opened: {dict(unopened)}; given up: {sum('given_up_at' in row for row in rows)}")
    print(f"pages with an embedded thumbnail: {sum(bool(row.get('load', {}).get('thumb')) for row in pages)}")
    slow_open = sorted(
        (row["open"]["wall"], row["open"]["peak"], row["file"]) for row in documents if "wall" in row["open"]
    )[-3:]
    print("slowest opens:", [(seconds, mib, Path(name).name) for seconds, mib, name in slow_open])
    print("\n| step | seconds: median / p90 / p99 / p99.9 / max | peak MiB: same |")
    print("| --- | --- | --- |")
    for step in ("load", "text", "render"):
        costs = [spent for row in pages if (spent := cost(row.get(step))) is not None]
        print(f"| {step} | {quantiles([c[0] for c in costs])} | {quantiles([float(c[1]) for c in costs])} |")
    print("\n| limits | render fails | by | text fails | by |")
    print("| --- | --- | --- | --- | --- |")
    for timeout_s, memory_mib in GRID:
        cells = []
        for call in ("render", "text"):
            verdicts = Counter(verdict(row, call, timeout_s, memory_mib) for row in pages)
            failed = {key: count for key, count in verdicts.items() if key not in ("ok", "error")}
            cells += [
                str(sum(failed.values())),
                ", ".join(f"{key} {count}" for key, count in sorted(failed.items())) or "-",
            ]
        print(f"| {timeout_s:g} s, {memory_mib} MiB | {' | '.join(cells)} |")

    def weight(row: dict[str, Any]) -> float:
        spent = [cost(row.get(step)) for step in ("load", "text", "render")]
        return max((seconds / 10 + mib / 1024 for seconds, mib in filter(None, spent)), default=0.0)

    print(f"\ncostliest {top} pages (seconds, peak MiB):")
    for row in sorted(pages, key=weight, reverse=True)[:top]:
        parts = []
        for step in ("load", "text", "render"):
            found = row.get(step)
            if found is None:
                parts.append(f"{step} -")
            elif "stopped" in found:
                parts.append(f"{step} {found['stopped'].upper()} {found['wall']:.1f}s {found['peak']}")
            elif "error" in found:
                parts.append(f"{step} error")
            else:
                parts.append(f"{step} {found['wall']:.2f}s {found['peak']}")
        objects = row.get("load", {}).get("objects")
        name = "/".join(Path(row["file"]).parts[-2:])
        print(
            f"- {name}:{row['page']}  {'; '.join(parts)}; objects {objects}; chars {row.get('text', {}).get('chars')}"
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("census", nargs="+", type=Path)
    parser.add_argument("--top", type=int, default=15)
    args = parser.parse_args()
    for path in args.census:
        report(path, args.top)


if __name__ == "__main__":
    main()
