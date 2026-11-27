# pdfguard

Read PDFs with [pypdfium2](https://github.com/pypdfium2-team/pypdfium2) without letting one take your process down.

pdfguard runs PDFium in worker processes, one for each document unless you open it with more, each under a
time limit and a memory limit. A page that hangs, runs out of memory or crashes PDFium raises an exception
instead of taking your process with it, and the rest of the document stays readable.

pdfguard's own two methods, `document.text` and `document.render`, read a page by its index, and the rest of
pypdfium2 is in `document.pdf`, as it is, running in the worker under the same limits. It runs on macOS, Linux
and Windows and needs Python 3.13 or later.

```python
import pdfguard

with pdfguard.open("report.pdf") as document:
    # By index, where pypdfium2 would have you iterate over pages: a page belongs to its worker and is lost
    # with it, but an index reads the same page in the worker that replaces it.
    for index in range(len(document)):  # len() asks the worker, and can fail as any call can
        try:
            text = document.text(index)
            bitmap = document.render(index, long_edge=1024, color="gray")  # or dpi=150; color="rgb"
        except pdfguard.PdfError as error:
            ...  # this page only: the next one reads as usual

    title = document.pdf.get_metadata_value("Title")  # pypdfium2's own API, in the worker too
```

A negative index counts from the end, as in a list.

A file is opened by its path. A document you already have in memory opens from its `bytes`, which each
worker is given a copy of: `pdfguard.open(response.content)`.

A `Bitmap` has `width`, `height`, `color` and `data`: the rows from the top, without padding, one byte a pixel
for `"gray"` and three for `"rgb"`. `render` draws in gray unless you pass `color="rgb"`, where pypdfium2
draws in color. The page is drawn on white, with its annotations and form fields.

It is not pypdfium2's `PdfBitmap`, which holds its pixels in the worker, where they would be lost with it
and could be read only through calls into it. A `Bitmap`'s pixels are `bytes` in your process, drawn by the
worker straight into memory the two processes share. Its rows are packed, as pypdfium2's are, and its color
pixels are red first, where pypdfium2's are blue first unless you pass `rev_byteorder=True`. `to_pil()` and
`to_numpy()` are as pypdfium2's, and `dpi=72` is pypdfium2's `scale=1`.

```python
image = bitmap.to_pil()  # needs Pillow
array = bitmap.to_numpy()  # height x width, x 3 for "rgb"; needs numpy
```

## Pages too costly to draw

A page that passes a limit only while it is drawn often draws within it at a smaller size, and otherwise can
still give part of a picture. `render(index, ..., partial=True)`, when its worker is stopped or dies while
drawing (a `WorkerLost`), gives back what PDFium had drawn by then, on white, as a
`Bitmap` as large as the one asked for, whose `complete` is false. It raises as usual when nothing had been
drawn, as for a page stopped inside the decoding of one large image, and for every other failure.

pdfguard does not fall back on these by itself: each attempt is a call of its own, under the limits. To try
them in turn:

```python
try:
    bitmap = document.render(index, long_edge=1024)
except pdfguard.WorkerLost:
    # Stopped again, it gives what it had drawn, with bitmap.complete false.
    bitmap = document.render(index, long_edge=256, partial=True)
```

A page's text needs neither: it reads even where drawing fails.

## Many small documents, or a few long ones

Two options, for the two cases. Neither changes what a call gives back.

`pdfguard.warm(2)` keeps two workers started and idle. A document takes one when it is opened, or when it
replaces a worker it lost, and another is started in its place. Opening then takes about 6 ms, where starting
a worker takes about 65. An idle worker also has PDFium find the system's fonts, which the first page with
text otherwise waits about 15 ms for. This is the same work, done ahead on a processor that would otherwise be
idle: it speeds up a loop that reads one document after another, and does little for a pool of threads that
already keeps every processor busy. Each idle worker holds about 20 MiB, and `pdfguard.warm(0)` ends them.

`pdfguard.open(path, workers=4)` lets four threads read one document at once:

```python
with pdfguard.open("long.pdf", workers=4) as document, ThreadPoolExecutor(4) as pool:
    bitmaps = list(pool.map(document.render, range(len(document))))
```

The other workers start when they are first needed. Each opens the document itself and has the limits to
itself, so four workers may hold four times `memory_mib`. `document.pdf` is the first worker's alone: the others
read the file as it is on disk, or the bytes it was opened from, without what you changed through `pdf`. With one thread reading at a time every
call goes to the first worker, and nothing differs from `workers=1`.

## The rest of pypdfium2

`document.pdf` is the document as pypdfium2 opened it in the worker, a `pypdfium2.PdfDocument`, and
`document.pdfium` is the `pypdfium2` module there. Use them as you would use pypdfium2:

```python
with pdfguard.open("report.pdf") as document:
    pdf = document.pdf
    pdf.get_metadata_dict()  # {"Title": "Quarterly report", ...}
    [(item.level, item.get_title()) for item in pdf.get_toc()]

    page = pdf[0]
    textpage = page.get_textpage()
    textpage.get_text_bounded(left=72, bottom=600, right=540, top=720)
    [textpage.get_charbox(i) for i in range(textpage.count_chars())]
    image = page.render(scale=2).to_pil()  # a Pillow image, in your process

    raw = document.pdfium.raw  # the raw API takes the same objects
    raw.FPDFText_CountChars(textpage)
```

Each call runs in the worker, under the limits. What it gives back comes to your process as itself if it can
be copied: numbers, strings, tuples, lists, dicts, Pillow images, numpy arrays. pypdfium2's own objects, and
those of ctypes, stay in the worker, and what you get stands in for them: reading or setting an attribute,
calling a method, indexing and iterating all happen there. Arguments go the same way, a stand-in as the object
it stands for and anything else as a copy.

This is where it differs from pypdfium2 in your own process:

- A call that fails with a `WorkerLost` (`TimedOut`, `MemoryExceeded` or `Crashed`) takes the worker's objects
  with it: every page, text page or bitmap you held from it raises `Stale`. `document.pdf`, `document.pdfium`,
  `document.text` and `document.render` go on working, in a new worker that has opened the document again.
  Changes you had made to the document in memory are not in it.
- Each call has the time limit to itself, so a page read in three calls may take three times `timeout_s`.
- A worker is not replaced for `recycle_mib` while you hold objects from it. Let pages go when you are done
  with them.
- `isinstance(page, pypdfium2.PdfPage)` is false; `isinstance(page, pdfguard.Remote)` is true of every
  stand-in, and of nothing that was copied. An object you pass in, such as a buffer to save into, reaches the
  worker as a copy.
- The document is opened with `init_forms()` called, so that form fields are drawn. Leave closing it to
  `document.close()`.
- A bitmap is quicker through `document.render`, which draws into shared memory. See the costs below.

## Limits

```python
pdfguard.open(path, limits=pdfguard.Limits(timeout_s=5, memory_mib=512))
```

| Limit            | Default    | When it is passed                                                               |
| ---------------- | ---------- | ------------------------------------------------------------------------------- |
| `timeout_s`      | 10         | The call raises `TimedOut`, and the worker is replaced.                         |
| `memory_mib`     | 1024       | The call raises `MemoryExceeded`, and the worker is replaced.                   |
| `recycle_mib`    | half of it | Between calls, the worker is replaced if you hold nothing of it. No call fails. |
| `max_pixels`     | 16,000,000 | `document.render` gives a smaller bitmap, in the same shape.                    |
| `max_text_chars` | 1,000,000  | `document.text` raises `TextTooLong`.                                           |
| `max_result_mib` | 64         | A call on pypdfium2's API raises `ResultTooLarge`. The worker stays.            |

The time limit covers one call, including a new worker and reopening the document if the call needs them.
Memory is sampled every 20 ms, so a worker can pass the limit by what it allocates in that time before it is
stopped. A worker's memory is what its system charges the process with: the physical footprint on macOS,
resident and swapped memory on Linux, the commit charge on Windows. `recycle_mib` must be less than
`memory_mib`, which would otherwise always stop the worker first.

`document.worker_pids` are the process IDs of the workers serving the document now, the first worker's first,
without one that was lost and not yet replaced: to watch them from outside, or to see when one was replaced.

## Errors

All are subclasses of `PdfError`. From `document.text` and `document.render` they carry the page's index, as
the call was given it, as `index`; from anything else `index` is `None`.

- `WorkerLost`: the call ended its worker, and the next call starts another. It is one of these three:
  - `TimedOut`, `MemoryExceeded`: a limit was passed.
  - `Crashed`: the worker died, which is what a crash in PDFium looks like from here.
- `Encrypted`: the document needs a password (`pdfguard.open(path, password=...)`).
- `Damaged`: PDFium cannot read the document or the page. A `PdfiumError` from a call on pypdfium2's API
  arrives as this.
- `TextTooLong`: the page has more text than `max_text_chars`.
- `ResultTooLarge`: a call on pypdfium2's API gave back more than `max_result_mib`.
- `Stale`: the object was in a worker that has since been replaced.

A file that is missing or unreadable raises the usual `OSError`. Any other exception from a call on
pypdfium2's API, such as a `ValueError` or a `ctypes.ArgumentError` for a bad argument, is raised in your
process as it was in the worker.

## What it costs

On an 8 GB Apple M1:

- Opening a document starts a worker, which takes about 65 ms. For many small documents this is most of the
  time spent; for long ones it disappears. With `pdfguard.warm`, a loop that opens a one-page document, reads
  its text and closes it took 46, 37 and 32 ms a document with 1, 2 and 4 workers kept ready, and 82 ms with
  none. From four threads it took 28 ms with 4 kept ready and 33 ms with none.
- A 350-page document read from four threads was drawn in 1.13 s with one worker, 0.64 s with two and 0.53 s
  with four, and its text read in 0.25, 0.16 and 0.10 s.
- A call adds about 0.06 ms, on either API. A page's text is one call through `document.text`
  and three through pypdfium2's API.
- `document.render` draws into shared memory, so a bitmap's size adds only a fill with white before
  drawing and the copy into `bytes` after. A 23 MB bitmap of a simple page takes 6 ms that way and 63 ms as
  `page.render(scale=4).to_pil()`, which copies the image through a pipe. One of 1024 pixels in gray takes
  0.4 ms and 1.7 ms.
- A `Document` waits for its worker without holding the interpreter lock, so documents read in parallel from
  a thread pool, one worker each.

## What it is not

- A sandbox. The worker has the calling process's privileges, and the calling process trusts what the worker
  sends back. pdfguard keeps a costly or crashing file from taking your process with it, and does nothing
  against a file made to exploit PDFium.
- A way to read a page whose content passes the limits just to load. That page is lost, text and picture
  both. A page that is only too expensive to draw may draw smaller, and otherwise has `partial=True`.
- Usable across `os.fork()`. A document raises `RuntimeError` in a process forked after it was opened,
  and closing it there leaves the parent's worker alone: open the file again in the child.

In a container, bitmaps need room in `/dev/shm`, which Docker limits to 64 MB unless told otherwise
(`--shm-size`). A bitmap of the default `max_pixels` in `"rgb"` is 48 MB.

## Development

```sh
uv run pytest
uv run ruff format --check && uv run ruff check && uv run ty check
uv run scripts/soak.py DIRECTORY_OF_PDFS --jobs 6   # reads every page, reports outcomes and leftovers
```
