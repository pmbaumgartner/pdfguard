"""Spike only: for the pages a census shows failing at given limits, which cheaper readings come in under them.

    uv run python -I scripts/spike_ladder.py OUT_DIRECTORY CENSUS.jsonl... --timeout-s 10 --memory-mib 1024

A page is taken if its render or its text would have failed at the limits. Each
reading is then tried in a worker of its own, held to the limits from the
moment the document is opened, as one call on pdfguard is. Writes
OUT_DIRECTORY/ladder.jsonl and the drawings as PNG files; "like" compares a
drawing with the page's full drawing, made beside them under generous limits
when that can be made at all.
"""

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy
from PIL import Image

sys.path.insert(0, str(Path(__file__).parent))

from spike_harness import Stopped, Worker
from spike_report import verdict

GENEROUS = (90.0, 3072)
BIG = 4_000_000
ROUGH = ["no_smooth_image"]
# Each reading: the steps after the page is loaded.
READINGS: dict[str, list[tuple[str, dict[str, Any]]]] = {
    "full": [("render", {})],
    "small": [("render", {"max_edge": 256})],
    "rough": [("render", {"add": ROUGH})],
    "small_rough": [("render", {"max_edge": 256, "add": ROUGH})],
    "no_big": [("mask", {"min_pixels": BIG}), ("render", {})],
    "no_images": [("mask", {"kinds": ["image"]}), ("render", {})],
    "no_images_small": [("mask", {"kinds": ["image"]}), ("render", {"max_edge": 256})],
    "reduced": [("substitute", {"min_pixels": 1_000_000, "target": 1024}), ("render", {})],
    "partial": [("render_paused", {})],  # its budget is set from the time limit
    "cull": [("cull", {}), ("render", {})],
    "cull_small": [("cull", {"max_edge": 256}), ("render", {"max_edge": 256})],
    "draft": [("cull", {}), ("render", {"add": ROUGH})],
    "draft_small": [("cull", {"max_edge": 256}), ("render", {"max_edge": 256, "add": ROUGH})],
    "draft_reduced": [
        ("substitute", {"min_pixels": 1_000_000, "target": 1024}),
        ("cull", {}),
        ("render", {"add": ROUGH}),
    ],
    "draft_no_images": [("mask", {"kinds": ["image"]}), ("cull", {}), ("render", {"add": ROUGH})],
    "text": [("text", {})],
}
DRAWS = {"render", "render_paused"}


def read(path: str, index: int, reading: str, timeout_s: float, memory_mib: int, picture: Path) -> dict[str, Any]:
    """One reading under the limits: what stopped it, or what it cost."""
    began = time.perf_counter()
    peak = 0
    raw_out = picture.with_suffix(".gray")
    result: dict[str, Any] = {}
    with Worker() as worker:
        steps: list[tuple[str, dict[str, Any]]] = [("open", {"path": path}), ("load", {"index": index})]
        for op, arguments in [*steps, *READINGS[reading]]:
            left = timeout_s - (time.perf_counter() - began)
            if op in DRAWS:
                arguments = {**arguments, "out": str(raw_out)}
            if op == "render_paused":
                # Stop drawing with a fifth of the limit, or half a second, to spare.
                arguments["budget_s"] = max(0.05, left - max(0.5, timeout_s / 5))
            try:
                result = worker.ask(op, timeout_s=max(left, 0.001), memory_mib=memory_mib, **arguments)
            except Stopped as stopped:
                return {"outcome": stopped.reason, "at": op, "wall": round(time.perf_counter() - began, 3)}
            except RuntimeError as error:
                return {"outcome": "error", "at": op, "detail": str(error)[:200]}
            peak = max(peak, result["peak"])
    row: dict[str, Any] = {"outcome": "ok", "wall": round(time.perf_counter() - began, 3), "peak": peak}
    for key in ("ink", "status", "asked", "widest_gap", "chars", "targets"):
        if key in result:
            row[key] = result[key]
    if "width" in result and raw_out.exists():
        pixels = numpy.frombuffer(raw_out.read_bytes(), numpy.uint8).reshape(result["height"], result["width"])
        Image.fromarray(pixels).save(picture)
        raw_out.unlink()
        row["picture"] = picture.name
    return row


def like(picture: Path, full: Path) -> float | None:
    if not picture.exists() or not full.exists():
        return None
    ours, theirs = Image.open(picture), Image.open(full)
    if ours.size != theirs.size:
        ours = ours.resize(theirs.size, Image.Resampling.BILINEAR)
    difference = numpy.abs(numpy.asarray(ours, numpy.int16) - numpy.asarray(theirs, numpy.int16))
    return round(1 - float(difference.mean()) / 255, 4)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    parser.add_argument("census", nargs="*", type=Path)
    parser.add_argument("--timeout-s", type=float, default=10.0)
    parser.add_argument("--memory-mib", type=int, default=1024)
    parser.add_argument("--most", type=int, default=200, help="Pages tried at most, the first of each document first")
    parser.add_argument("--per-document", type=int, default=2)
    parser.add_argument("--rerun", action="store_true", help="Take the pages whose full reading failed in OUT's ladder")
    parser.add_argument("--only", default=",".join(READINGS))
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    chosen: list[dict[str, Any]] = []
    taken: dict[str, int] = {}
    earlier = args.out / "ladder.jsonl"
    if args.rerun:
        for line in earlier.open():
            item = json.loads(line)
            if item["readings"]["full"]["outcome"] != "ok" and item["readings"]["full"].get("at") == "render":
                chosen.append({"file": item["file"], "page": item["page"], "census": item["census"]})
    for census in [] if args.rerun else args.census:
        for line in census.open():
            row = json.loads(line)
            if "page" not in row:
                continue
            failed = {call: verdict(row, call, args.timeout_s, args.memory_mib) for call in ("render", "text")}
            if all(value in ("ok", "error") for value in failed.values()):
                continue
            if taken.get(row["file"], 0) < args.per_document:
                taken[row["file"]] = taken.get(row["file"], 0) + 1
                chosen.append({"file": row["file"], "page": row["page"], "census": failed})
    print(len(chosen), "pages fail at these limits;", len(taken), "documents", flush=True)
    with (args.out / ("ladder2.jsonl" if args.rerun else "ladder.jsonl")).open("a") as out:
        for item in chosen[: args.most]:
            stem = f"{Path(item['file']).stem}-p{item['page']}"
            reference = args.out / f"{stem}-reference.png"
            if not args.rerun:
                item["reference"] = read(item["file"], item["page"], "full", *GENEROUS, reference)
            item["readings"] = {}
            for reading in args.only.split(","):
                picture = args.out / f"{stem}-{reading}.png"
                got = read(item["file"], item["page"], reading, args.timeout_s, args.memory_mib, picture)
                if "picture" in got:
                    got["like"] = like(picture, reference)
                item["readings"][reading] = got
            out.write(json.dumps(item) + "\n")
            out.flush()
            summary = " ".join(
                f"{name}={got['outcome'] if got['outcome'] != 'ok' else 'OK'}" for name, got in item["readings"].items()
            )
            print(f"{stem[:40]:40} {summary}", flush=True)


if __name__ == "__main__":
    main()
