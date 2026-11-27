"""Spike only: a PDFium process with instruments, driven by spike_harness.py.

    python scripts/spike_worker.py

Reads one JSON request a line on its standard input, {"op": NAME, ...}, and
answers each with one JSON line on its standard output: {"ok": RESULT, "wall":
SECONDS, "cpu": SECONDS} or {"error": TEXT}. One document and one page are held
at a time. Nothing here is pdfguard's own worker; it only measures what one
could do.
"""

import ctypes
import io
import json
import logging
import os
import sys
import time
from typing import Any

import pypdfium2 as pdfium
import pypdfium2.raw as raw

from pdfguard._footprint import footprint

WHITE = 0xFFFFFFFF
BASE_FLAGS = raw.FPDF_ANNOT | raw.FPDF_RENDER_LIMITEDIMAGECACHE | raw.FPDF_GRAYSCALE
FLAGS = {
    "annot": raw.FPDF_ANNOT,
    "limited_cache": raw.FPDF_RENDER_LIMITEDIMAGECACHE,
    "no_smooth_image": raw.FPDF_RENDER_NO_SMOOTHIMAGE,
    "no_smooth_path": raw.FPDF_RENDER_NO_SMOOTHPATH,
    "no_smooth_text": raw.FPDF_RENDER_NO_SMOOTHTEXT,
    "halftone": raw.FPDF_RENDER_FORCEHALFTONE,
    "printing": raw.FPDF_PRINTING,
}
KINDS = {
    raw.FPDF_PAGEOBJ_TEXT: "text",
    raw.FPDF_PAGEOBJ_PATH: "path",
    raw.FPDF_PAGEOBJ_IMAGE: "image",
    raw.FPDF_PAGEOBJ_SHADING: "shading",
    raw.FPDF_PAGEOBJ_FORM: "form",
}
STATUS = {
    raw.FPDF_RENDER_READY: "ready",
    raw.FPDF_RENDER_TOBECONTINUED: "paused",
    raw.FPDF_RENDER_DONE: "done",
    raw.FPDF_RENDER_FAILED: "failed",
}
PAUSE_CALLBACK: Any = next(field[1] for field in raw.IFSDK_PAUSE._fields_ if field[0] == "NeedToPauseNow")
MIB = 2**20


class State:
    document: Any = None
    page: Any = None


def flags_of(add: list[str], drop: list[str]) -> int:
    flags = BASE_FLAGS
    for name in add:
        flags |= FLAGS[name]
    for name in drop:
        flags &= ~FLAGS[name]
    return flags


def bitmap_size(max_edge: int) -> tuple[int, int]:
    width, height = State.page.get_size()
    scale = max_edge / max(width, height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def drawn(pixels: Any, width: int, height: int, out: str | None) -> dict[str, Any]:
    data = bytes(pixels)
    if out:
        with open(out, "wb") as file:
            file.write(data)
    return {"width": width, "height": height, "ink": round(1 - data.count(255) / len(data), 4)}


def walk(holder: Any, in_form: bool, depth: int, budget: list[int]):
    """Every page object under the page or form, depth first: (object, its parent form or None, depth)."""
    count = raw.FPDFFormObj_CountObjects(holder) if in_form else raw.FPDFPage_CountObjects(holder)
    for i in range(count):
        if budget[0] <= 0:
            return
        budget[0] -= 1
        obj = raw.FPDFFormObj_GetObject(holder, i) if in_form else raw.FPDFPage_GetObject(holder, i)
        yield obj, (holder if in_form else None), depth
        if raw.FPDFPageObj_GetType(obj) == raw.FPDF_PAGEOBJ_FORM:
            yield from walk(obj, True, depth + 1, budget)


def filters_of(obj: Any) -> list[str]:
    names = []
    for i in range(raw.FPDFImageObj_GetImageFilterCount(obj)):
        size = raw.FPDFImageObj_GetImageFilter(obj, i, None, 0)
        buffer = ctypes.create_string_buffer(size)
        raw.FPDFImageObj_GetImageFilter(obj, i, buffer, size)
        names.append(buffer.value.decode("ascii", "replace"))
    return names


def pixel_size(obj: Any) -> tuple[int, int]:
    width, height = ctypes.c_uint(), ctypes.c_uint()
    raw.FPDFImageObj_GetImagePixelSize(obj, width, height)
    return width.value, height.value


def bounds_of(obj: Any) -> list[float]:
    box = [ctypes.c_float() for _ in range(4)]
    raw.FPDFPageObj_GetBounds(obj, *box)
    return [round(edge.value, 1) for edge in box]  # left, bottom, right, top


def op_open(path: str, forms: bool = True) -> dict[str, Any]:
    State.document = pdfium.PdfDocument(path)
    if forms:
        State.document.init_forms()
    return {"pages": len(State.document)}


def op_reopen(path: str) -> dict[str, Any]:
    """Open the file a second time beside nothing: the first document is closed."""
    op_close()
    State.document.close()
    return op_open(path)


def op_load(index: int) -> dict[str, Any]:
    State.page = State.document[index]
    width, height = State.page.get_size()
    return {
        "objects": raw.FPDFPage_CountObjects(State.page),
        "points": [round(width, 1), round(height, 1)],
        "thumb": raw.FPDFPage_GetRawThumbnailData(State.page, None, 0),
        "transparency": bool(raw.FPDFPage_HasTransparency(State.page)),
    }


def op_close() -> None:
    if State.page is not None:
        State.page.close()
        State.page = None


def op_text(keep: int = 0, max_chars: int | None = None) -> dict[str, Any]:
    textpage = State.page.get_textpage()
    try:
        count = textpage.count_chars()
        took = count if max_chars is None else min(count, max_chars)
        text = textpage.get_text_range(0, took) if took > 0 else ""
    finally:
        textpage.close()
    return {"chars": count, "length": len(text), "head": text[:keep]}


def op_render(
    max_edge: int = 1024,
    add: list[str] | None = None,
    drop: list[str] | None = None,
    out: str | None = None,
    forms: bool = True,
) -> dict[str, Any]:
    width, height = bitmap_size(max_edge)
    pixels = (ctypes.c_ubyte * (width * height))()
    bitmap = raw.FPDFBitmap_CreateEx(width, height, raw.FPDFBitmap_Gray, pixels, width)
    flags = flags_of(add or [], drop or [])
    try:
        raw.FPDFBitmap_FillRect(bitmap, 0, 0, width, height, WHITE)
        raw.FPDF_RenderPageBitmap(bitmap, State.page, 0, 0, width, height, 0, flags)
        if forms and State.page.formenv:
            raw.FPDF_FFLDraw(State.page.formenv, bitmap, State.page, 0, 0, width, height, 0, flags)
    finally:
        raw.FPDFBitmap_Destroy(bitmap)
    return drawn(pixels, width, height, out)


def op_render_paused(
    max_edge: int = 1024,
    budget_s: float = 1.0,
    stop_mib: int | None = None,
    add: list[str] | None = None,
    drop: list[str] | None = None,
    out: str | None = None,
) -> dict[str, Any]:
    """Draw progressively, and stop once budget_s has passed or this process holds over stop_mib."""
    width, height = bitmap_size(max_edge)
    pixels = (ctypes.c_ubyte * (width * height))()
    bitmap = raw.FPDFBitmap_CreateEx(width, height, raw.FPDFBitmap_Gray, pixels, width)
    began = last = time.perf_counter()
    asked, widest, why = 0, 0.0, None
    me = os.getpid()

    def need_to_pause(_: Any) -> int:
        nonlocal asked, widest, last, why
        now = time.perf_counter()
        asked += 1
        widest = max(widest, now - last)
        last = now
        if now - began > budget_s:
            why = "time"
        elif stop_mib is not None and footprint(me) > stop_mib * MIB:
            why = "memory"
        return why is not None

    pause = raw.IFSDK_PAUSE(version=1, NeedToPauseNow=PAUSE_CALLBACK(need_to_pause), user=None)
    flags = flags_of(add or [], drop or [])
    try:
        raw.FPDFBitmap_FillRect(bitmap, 0, 0, width, height, WHITE)
        status = raw.FPDF_RenderPageBitmap_Start(bitmap, State.page, 0, 0, width, height, 0, flags, pause)
        rounds = 1
        while status == raw.FPDF_RENDER_TOBECONTINUED and why is None:
            status = raw.FPDF_RenderPage_Continue(State.page, pause)
            rounds += 1
        raw.FPDF_RenderPage_Close(State.page)
    finally:
        raw.FPDFBitmap_Destroy(bitmap)
    tail = time.perf_counter() - last  # from the last question to the return
    return {
        **drawn(pixels, width, height, out),
        "status": STATUS.get(status, status),
        "why": why,
        "asked": asked,
        "widest_gap": round(max(widest, tail), 4),
        "rounds": rounds,
    }


def op_render_bands(max_edge: int = 1024, bands: int = 8, out: str | None = None) -> dict[str, Any]:
    """Draw the page in horizontal bands, each through a clip, into one bitmap of the full size."""
    width, height = bitmap_size(max_edge)
    points = State.page.get_size()
    pixels = (ctypes.c_ubyte * (width * height))()
    bitmap = raw.FPDFBitmap_CreateEx(width, height, raw.FPDFBitmap_Gray, pixels, width)
    matrix = raw.FS_MATRIX(width / points[0], 0, 0, height / points[1], 0, 0)
    try:
        raw.FPDFBitmap_FillRect(bitmap, 0, 0, width, height, WHITE)
        for band in range(bands):
            top, bottom = height * band // bands, height * (band + 1) // bands
            clip = raw.FS_RECTF(0, top, width, bottom)
            raw.FPDF_RenderPageBitmapWithMatrix(bitmap, State.page, matrix, clip, BASE_FLAGS)
    finally:
        raw.FPDFBitmap_Destroy(bitmap)
    return drawn(pixels, width, height, out)


def op_probe(metadata: bool = False, budget: int = 500_000, top: int = 12) -> dict[str, Any]:
    """What the page holds: objects by kind, and its images, largest first."""
    kinds: dict[str, int] = {}
    images: dict[tuple[Any, ...], dict[str, Any]] = {}
    left = [budget]
    deepest = 0
    for obj, _, depth in walk(State.page, False, 0, left):
        kind = KINDS.get(raw.FPDFPageObj_GetType(obj), "unknown")
        kinds[kind] = kinds.get(kind, 0) + 1
        deepest = max(deepest, depth)
        if kind != "image":
            continue
        width, height = pixel_size(obj)
        filters = filters_of(obj)
        encoded = raw.FPDFImageObj_GetImageDataRaw(obj, None, 0)
        key = (width, height, encoded, *filters)
        seen = images.get(key)
        if seen is not None:
            seen["draws"] += 1
            continue
        seen = images[key] = {
            "pixels": [width, height],
            "filters": filters,
            "encoded": encoded,
            "bounds": bounds_of(obj),
            "depth": depth,
            "draws": 1,
        }
        if metadata:
            began = time.perf_counter()
            found = raw.FPDF_IMAGEOBJ_METADATA()
            raw.FPDFImageObj_GetImageMetadata(obj, State.page, found)
            seen["bits_per_pixel"] = found.bits_per_pixel
            seen["colorspace"] = found.colorspace
            seen["metadata_s"] = round(time.perf_counter() - began, 4)
    largest = sorted(images.values(), key=lambda image: -image["pixels"][0] * image["pixels"][1])
    return {
        "kinds": kinds,
        "deepest": deepest,
        "walked": budget - left[0],
        "cut": left[0] <= 0,
        "images": len(images),
        "image_pixels": sum(i["pixels"][0] * i["pixels"][1] for i in largest),
        "drawn_pixels": sum(i["pixels"][0] * i["pixels"][1] * i["draws"] for i in largest),
        "largest": largest[:top],
    }


def op_mask(min_pixels: int = 4_000_000, how: str = "inactive", kinds: list[str] | None = None) -> dict[str, Any]:
    """Take images of at least min_pixels out of what is drawn: "inactive", "remove" or "bitmap" (one gray pixel).
    With kinds, take out every object of those kinds instead, whatever its size."""
    hit = 0
    targets = []
    for obj, parent, _ in walk(State.page, False, 0, [2_000_000]):
        kind = KINDS.get(raw.FPDFPageObj_GetType(obj), "unknown")
        if kinds is not None:
            if kind in kinds:
                targets.append((obj, parent))
        elif kind == "image":
            width, height = pixel_size(obj)
            if width * height >= min_pixels:
                targets.append((obj, parent))
    gray = None
    for obj, parent in targets:
        if how == "inactive":
            hit += bool(raw.FPDFPageObj_SetIsActive(obj, False))
        elif how == "remove":
            done = raw.FPDFFormObj_RemoveObject(parent, obj) if parent else raw.FPDFPage_RemoveObject(State.page, obj)
            hit += bool(done)
        elif how == "bitmap":
            if gray is None:
                gray = raw.FPDFBitmap_Create(1, 1, 0)
                raw.FPDFBitmap_FillRect(gray, 0, 0, 1, 1, 0xFFC0C0C0)
            hit += bool(raw.FPDFImageObj_SetBitmap(None, 0, obj, gray))
        else:
            raise ValueError(how)
    if gray is not None:
        raw.FPDFBitmap_Destroy(gray)
    return {"targets": len(targets), "hit": hit}


def op_cull(max_edge: int = 1024, min_px: float = 1.0, budget: int = 2_000_000) -> dict[str, Any]:
    """Take out of what is drawn every object that would cover under min_px pixels each way in a drawing of
    max_edge: paths, text, shadings, images, and whole forms. An object inside a form is measured through the
    matrices of the forms around it."""
    width, _ = bitmap_size(max_edge)
    scale = width / State.page.get_size()[0]
    limit = min_px / scale  # in points
    seen = hit = 0
    box = [ctypes.c_float() for _ in range(4)]
    matrix = raw.FS_MATRIX()

    def visit(holder: Any, in_form: bool, a: float, b: float, c: float, d: float) -> None:
        nonlocal seen, hit
        count = raw.FPDFFormObj_CountObjects(holder) if in_form else raw.FPDFPage_CountObjects(holder)
        for i in range(count):
            if seen >= budget:
                return
            seen += 1
            obj = raw.FPDFFormObj_GetObject(holder, i) if in_form else raw.FPDFPage_GetObject(holder, i)
            if not raw.FPDFPageObj_GetBounds(obj, *box):
                continue
            wide, high = box[2].value - box[0].value, box[3].value - box[1].value
            if abs(a) * wide + abs(c) * high < limit and abs(b) * wide + abs(d) * high < limit:
                hit += bool(raw.FPDFPageObj_SetIsActive(obj, False))
            elif raw.FPDFPageObj_GetType(obj) == raw.FPDF_PAGEOBJ_FORM and raw.FPDFPageObj_GetMatrix(obj, matrix):
                fa, fb, fc, fd = matrix.a, matrix.b, matrix.c, matrix.d
                visit(obj, True, fa * a + fb * c, fa * b + fb * d, fc * a + fd * c, fc * b + fd * d)

    visit(State.page, False, 1.0, 0.0, 0.0, 1.0)
    return {"seen": seen, "hit": hit, "cut": seen >= budget}


def op_substitute(min_pixels: int = 4_000_000, target: int = 2048, most: int = 16) -> dict[str, Any]:
    """Put a reduced decode, by Pillow, in place of each image of at least min_pixels that Pillow can read:
    JPEG by DCT scaling, JPEG 2000 by leaving resolution levels out. The replacement's longer edge is at least
    target pixels where the image's own is. It changes the document, not only the page. At most most images."""
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = None
    done, skipped, seconds = 0, [], 0.0
    seen: set[tuple[int, int, int]] = set()
    for obj, _, _ in walk(State.page, False, 0, [2_000_000]):
        if raw.FPDFPageObj_GetType(obj) != raw.FPDF_PAGEOBJ_IMAGE:
            continue
        width, height = pixel_size(obj)
        if width * height < min_pixels:
            continue
        filters = filters_of(obj)
        if filters not in (["DCTDecode"], ["JPXDecode"]) or done == most:
            skipped.append(filters)
            continue
        began = time.perf_counter()
        size = raw.FPDFImageObj_GetImageDataRaw(obj, None, 0)
        if (size, width, height) in seen:
            continue  # the same stream drawn again shows the replacement already
        encoded = ctypes.create_string_buffer(size)
        raw.FPDFImageObj_GetImageDataRaw(obj, encoded, size)
        image = Image.open(io.BytesIO(encoded.raw))
        if filters == ["DCTDecode"]:
            image.draft("RGB", (target, target))
        else:
            reduce = 0
            while max(width, height) >> (reduce + 1) >= target and reduce < 5:
                reduce += 1
            image.reduce = reduce  # ty: ignore[invalid-assignment]
        image = image.convert("RGBX")
        small = raw.FPDFBitmap_CreateEx(image.width, image.height, raw.FPDFBitmap_BGRx, None, 0)
        stride = raw.FPDFBitmap_GetStride(small)
        rows = image.tobytes("raw", "BGRX", stride)
        ctypes.memmove(raw.FPDFBitmap_GetBuffer(small), rows, len(rows))
        raw.FPDFImageObj_SetBitmap(None, 0, obj, small)
        raw.FPDFBitmap_Destroy(small)
        seen.add((size, width, height))
        seconds += time.perf_counter() - began
        done += 1
    return {"done": done, "skipped": skipped[:8], "seconds": round(seconds, 4)}


def op_thumbnail(out: str | None = None) -> dict[str, Any]:
    bitmap = raw.FPDFPage_GetThumbnailAsBitmap(State.page)
    if not bitmap:
        return {"found": False}
    try:
        width, height = raw.FPDFBitmap_GetWidth(bitmap), raw.FPDFBitmap_GetHeight(bitmap)
        result = {"found": True, "width": width, "height": height, "format": raw.FPDFBitmap_GetFormat(bitmap)}
        if out:
            stride = raw.FPDFBitmap_GetStride(bitmap)
            data = ctypes.string_at(raw.FPDFBitmap_GetBuffer(bitmap), stride * height)
            with open(out, "wb") as file:
                file.write(data)
            result["stride"] = stride
        return result
    finally:
        raw.FPDFBitmap_Destroy(bitmap)


def op_footprint() -> dict[str, Any]:
    return {"mib": footprint(os.getpid()) // MIB}


OPS = {name[3:]: value for name, value in list(globals().items()) if name.startswith("op_")}


def main() -> None:
    logging.getLogger("pypdfium2").setLevel(logging.ERROR)
    for line in sys.stdin:
        request = json.loads(line)
        wall, cpu = time.perf_counter(), time.process_time()
        try:
            reply: dict[str, Any] = {"ok": OPS[request.pop("op")](**request)}
        except Exception as error:
            reply = {"error": f"{type(error).__name__}: {error}"}
        reply["wall"] = round(time.perf_counter() - wall, 5)
        reply["cpu"] = round(time.process_time() - cpu, 5)
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
