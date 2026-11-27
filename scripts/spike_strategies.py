"""Spike only: tries each way of reading an expensive page, each in a worker of its own, and records the cost.

    uv run python -I scripts/spike_strategies.py OUT_DIRECTORY PDF:PAGE... [--only NAME,NAME]

Writes OUT_DIRECTORY/results.jsonl, one line a page and recipe, and each
drawing as OUT_DIRECTORY/STEM-pPAGE-RECIPE.png. "like" is how close a drawing
is to the page's full drawing at the same size: 1 minus the mean difference of
their pixels, as a share of the full range.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import numpy
from PIL import Image

sys.path.insert(0, str(Path(__file__).parent))

from spike_harness import Stopped, Worker

TIMEOUT_S, MEMORY_MIB = 90.0, 3072
BIG = 4_000_000  # pixels: an image of this many or more counts as large

# Each recipe: the steps after the page is loaded. The last step that draws gives the picture.
RECIPES: dict[str, list[tuple[str, dict[str, Any]]]] = {
    "full@256": [("render", {"max_edge": 256})],
    "full@1024": [("render", {"max_edge": 1024})],
    "full@4096": [("render", {"max_edge": 4096})],
    "text": [("text", {})],
    "no_smooth_image": [("render", {"add": ["no_smooth_image"]})],
    "halftone": [("render", {"add": ["halftone"]})],
    "no_smooth_all": [("render", {"add": ["no_smooth_image", "no_smooth_path", "no_smooth_text"]})],
    "whole_cache": [("render", {"drop": ["limited_cache"]})],
    "paused_1s": [("render_paused", {"budget_s": 1.0})],
    "paused_256mib": [("render_paused", {"budget_s": 60.0, "stop_mib": 256})],
    "probe": [("probe", {})],
    "probe_metadata": [("probe", {"metadata": True})],
    "big_inactive": [("mask", {"min_pixels": BIG, "how": "inactive"}), ("render", {})],
    "big_removed": [("mask", {"min_pixels": BIG, "how": "remove"}), ("render", {})],
    "big_gray": [("mask", {"min_pixels": BIG, "how": "bitmap"}), ("render", {})],
    "no_images": [("mask", {"kinds": ["image"], "how": "inactive"}), ("render", {})],
    "no_images_text": [("mask", {"kinds": ["image"], "how": "inactive"}), ("text", {})],
    "big_reduced": [("substitute", {"min_pixels": BIG, "target": 2048}), ("render", {})],
    "thumbnail": [("thumbnail", {})],
    "cull_1px": [("cull", {"min_px": 1.0}), ("render", {})],
    "cull_3px": [("cull", {"min_px": 3.0}), ("render", {})],
    "draft": [("cull", {"min_px": 1.0}), ("render", {"add": ["no_smooth_image"]})],
    "cull_3px@256": [("cull", {"min_px": 3.0, "max_edge": 256}), ("render", {"max_edge": 256})],
    "bands8": [("render_bands", {"bands": 8})],
    "bands32": [("render_bands", {"bands": 32})],
    "bands8@4096": [("render_bands", {"bands": 8, "max_edge": 4096})],
    "bands32@4096": [("render_bands", {"bands": 32, "max_edge": 4096})],
}
DRAWS = {"render", "render_paused", "render_bands"}


def run(path: str, index: int, recipe: str, picture: Path) -> dict[str, Any]:
    """The recipe in a fresh worker: each step's cost, the whole's wall time, and the most memory held."""
    row: dict[str, Any] = {"recipe": recipe, "steps": {}}
    wall, peak = 0.0, 0
    raw_out = picture.with_suffix(".gray")
    with Worker() as worker:
        steps: list[tuple[str, dict[str, Any]]] = [("open", {"path": path}), ("load", {"index": index})]
        steps += RECIPES[recipe]
        for op, arguments in steps:
            if op in DRAWS:
                arguments = {**arguments, "out": str(raw_out)}
            try:
                result: dict[str, Any] = worker.ask(op, timeout_s=TIMEOUT_S, memory_mib=MEMORY_MIB, **arguments)
            except Stopped as stopped:
                result = {"stopped": stopped.reason, **stopped.cost}
            except RuntimeError as error:
                result = {"error": str(error)}
            wall += result.get("wall", 0.0)
            peak = max(peak, result.get("peak", 0))
            row["steps"][op] = result
            if "stopped" in result or "error" in result:
                row["failed"] = f"{op}: {result.get('stopped') or result.get('error')}"
                break
    row["wall"], row["peak"] = round(wall, 3), peak
    drawing = next((row["steps"][op] for op in DRAWS if op in row["steps"] and "width" in row["steps"][op]), None)
    if drawing is not None and raw_out.exists():
        pixels = numpy.frombuffer(raw_out.read_bytes(), numpy.uint8).reshape(drawing["height"], drawing["width"])
        Image.fromarray(pixels).save(picture)
        raw_out.unlink()
        row["picture"] = picture.name
    return row


def like(picture: Path, full: Path) -> float | None:
    if not picture.exists() or not full.exists():
        return None
    ours, theirs = Image.open(picture), Image.open(full)
    if ours.size != theirs.size:
        return None
    difference = numpy.abs(numpy.asarray(ours, numpy.int16) - numpy.asarray(theirs, numpy.int16))
    return round(1 - float(difference.mean()) / 255, 4)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    parser.add_argument("pages", nargs="+", help="PDF:PAGE")
    parser.add_argument("--only", default=",".join(RECIPES))
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    recipes = args.only.split(",")
    with (args.out / "results.jsonl").open("a") as results:
        for item in args.pages:
            path, _, page = item.rpartition(":")
            index = int(page)
            stem = f"{Path(path).stem}-p{index}"
            full = args.out / f"{stem}-full@1024.png"
            for recipe in recipes:
                picture = args.out / f"{stem}-{recipe}.png"
                row = {"file": path, "page": index, **run(path, index, recipe, picture)}
                if "picture" in row and recipe != "full@1024":
                    row["like"] = like(picture, full)
                results.write(json.dumps(row) + "\n")
                results.flush()
                cost = f"{row['wall']:8.3f} s {row['peak']:5d} MiB"
                print(f"{stem:28} {recipe:16} {cost}  like={row.get('like')}  {row.get('failed', '')}", flush=True)


if __name__ == "__main__":
    main()
