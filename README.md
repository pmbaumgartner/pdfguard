# pdfguard

Read PDFs with [pypdfium2](https://github.com/pypdfium2-team/pypdfium2) without letting a bad file take your
process down.

pdfguard runs PDFium in a worker process, under a time limit and a memory limit. A page that hangs, runs out of
memory or crashes PDFium raises an exception in your process instead, and the rest of the document stays
readable.

- `document.text` and `document.render` read a page by its index.
- `document.pdf` is the rest of pypdfium2, unchanged, running in the worker under the same limits.
- It runs on macOS, Linux and Windows, and needs Python 3.13 or later.

```sh
pip install pdfguard
```

## Reading a document

```python
import pdfguard

with pdfguard.open("report.pdf") as document:
    for index in range(len(document)):
        try:
            text = document.text(index)
            bitmap = document.render(index, long_edge=1024)
        except pdfguard.PdfError as error:
            print(f"page {error.index}: {error!r}")  # this page only: the next one reads as usual

    title = document.pdf.get_metadata_value("Title")  # pypdfium2's own API, in the worker
```

`pdfguard.open` takes a path, or a document you already hold as `bytes` (`pdfguard.open(response.content)`),
of which each worker is given a copy. An encrypted document needs `password=`. Every worker opens a path for
itself, so the file must not change while the document is open: to read it as it is now, whatever becomes of the
file, give its bytes (`pdfguard.open(Path("report.pdf").read_bytes())`).

Pages are read by index, not by iterating over page objects as in pypdfium2: a page object belongs to its worker
and is lost with it, while an index reads the same page in the worker that replaces it. A negative index counts
from the end. `len(document)` is counted once, when the document is opened: it asks no worker, and cannot fail.

## Text and bitmaps

`document.text(index)` is the page's text, in the order PDFium reads it.

`document.render(index)` draws the page as a `Bitmap`:

```python
bitmap = document.render(index, dpi=150)  # or long_edge=1024; 72 dpi if neither is given
bitmap = document.render(index, long_edge=1024, color="rgb")  # gray unless asked for "rgb"

image = bitmap.to_pil()  # needs Pillow
array = bitmap.to_numpy()  # height x width, x 3 for "rgb", read-only; needs numpy
```

A `Bitmap` has `width`, `height`, `color`, `data` and `complete`. `data` holds the rows from the top, with no
padding: one byte per pixel for `"gray"`, three for `"rgb"`, red first. The page is drawn on white, with its
annotations and form fields.

The worker draws straight into memory it shares with your process, so `data` is plain `bytes` that outlive the
worker. pypdfium2's `PdfBitmap`, by contrast, keeps its pixels in the worker, where they are lost with it. Coming
from pypdfium2: `dpi=72` is `scale=1`, and color pixels are red first where pypdfium2's are blue first unless
you pass `rev_byteorder=True`.

### Pages too costly to draw

A page that passes a limit only while it is being drawn often draws within it at a smaller size. Failing that,
`partial=True` gives back what PDFium had drawn by the time its worker was stopped or died:

```python
try:
    bitmap = document.render(index, long_edge=1024)
except pdfguard.WorkerLost:
    bitmap = document.render(index, long_edge=256, partial=True)  # bitmap.complete is False if stopped again
```

With `partial=True`, a render that ends in `WorkerLost` returns a `Bitmap` of the full requested size, holding
what had been drawn on white, with `complete` false. It still raises if nothing had been drawn yet (for
example, when the worker was stopped while decoding one large image) and for every other failure.

pdfguard never retries by itself: each attempt is a call of its own, under the limits. A page's text needs
neither fallback: it is read without drawing the page, and reads even where drawing fails.

## Errors

A document or page that cannot be read within the limits raises a subclass of `pdfguard.PdfError`. Its `index`
is the page's index, as the call was given it, for `document.text` and `document.render`, even when what failed
was opening the document in a new worker for the call, and `None` for anything else.

- `WorkerLost`: the call ended its worker, and the next call starts another. It is one of:
  - `TimedOut`: the call passed `timeout_s`.
  - `MemoryExceeded`: the worker passed `memory_mib`.
  - `Crashed`: the worker died, which is what a crash in PDFium looks like from outside.
- `Encrypted`: the document needs a password, or a different one, or uses encryption PDFium doesn't support.
- `Damaged`: PDFium cannot read the document or the page. A `PdfiumError` from pypdfium2's API arrives as this.
- `TextTooLong`: the page has more text than `max_text_chars`.
- `ResultTooLarge`: a call on pypdfium2's API gave back more than `max_result_mib`.
- `Stale`: the object was in a worker that has since been replaced.

Everything else raises Python's usual errors, which are not `PdfError`s. A missing or unreadable file raises
`OSError`, when the document is opened and when a new worker opens it again. A page index outside the document
raises `IndexError`, and reading a closed document raises `ValueError`. Any other exception from a call on
pypdfium2's API, such as a `ValueError` or a `ctypes.ArgumentError` for a bad argument, is raised in your
process as it was in the worker. The exceptions are an error that cannot be copied to your process (it is
pypdfium2's own, carries a pypdfium2 object, or cannot be pickled), which is raised as a `RuntimeError` that
names it, and an error over `max_result_mib`, which is raised as `ResultTooLarge`. An error raised in the
worker that is not a `PdfError` brings the traceback it had there, which prints above your own.

## Limits

```python
pdfguard.open(path, limits=pdfguard.Limits(timeout_s=5, memory_mib=512))
```

| Limit            | Default    | When it is passed                                                                                   |
| ---------------- | ---------- | --------------------------------------------------------------------------------------------------- |
| `timeout_s`      | 10         | The call raises `TimedOut`, and the worker is replaced. Starting a new one has its own `timeout_s`. |
| `memory_mib`     | 1024       | The call raises `MemoryExceeded`, and the worker is replaced.                                       |
| `recycle_mib`    | half of it | Between calls, the worker is replaced. No call fails. Objects you hold of it can delay this.        |
| `max_pixels`     | 16,000,000 | `document.render` gives a smaller bitmap, in the same shape.                                        |
| `max_text_chars` | 1,000,000  | `document.text` raises `TextTooLong`.                                                               |
| `max_result_mib` | 64         | A call on pypdfium2's API raises `ResultTooLarge`. The worker stays.                                |

- The time limit covers one call, from when its worker is ready for it to when the last byte of the answer has
  arrived. A call that needs a new worker first gives it a time limit of its own to start and open the document,
  so it can take twice `timeout_s`, as opening a document does. Time spent waiting for another thread's call on
  the same worker is not counted.
- Memory is what the system charges the process with: the physical footprint on macOS, resident plus swapped
  memory on Linux, the commit charge on Windows. Windows itself refuses the worker any memory past the limit. On
  macOS and Linux, memory is sampled every 20 ms, so a worker can pass the limit by what it allocates in that time
  before it is stopped. On Linux, a worker also asks the kernel to end it before any other process if the system
  or its container runs out of memory, which the call sees as `Crashed`.
- A worker keeps some memory from every page it reads; `recycle_mib` replaces it before a long document creeps
  up to `memory_mib`. It must be less than `memory_mib`. Finding a page far into a long document can take more
  than `recycle_mib` in any worker, so a worker that replaced one and is over `recycle_mib` after its own first
  call is kept until it holds halfway from there to `memory_mib`.

`document.worker_pids` are the process IDs of the workers serving the document now, the first worker's first, so
you can watch them from outside or see when one was replaced. A worker that was lost and not yet replaced has
none.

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

Each call runs in the worker, under the limits. A result that can be copied comes to your process as itself:
numbers, strings, tuples, lists, dicts, Pillow images, numpy arrays. pypdfium2's own objects, and those of
ctypes, stay in the worker, and you get a `pdfguard.Proxy` for each: reading or setting an attribute, calling a
method, indexing and iterating all happen there. Arguments go the same way: a `Proxy` as the object it stands
for, anything else as a copy. A `Proxy` from another document raises `ValueError`.

Where this differs from pypdfium2 in your own process:

- It is for reading: changing the document through `document.pdf` is not supported. A worker can be replaced
  between any two calls, when it is lost or recycled (`recycle_mib`), and its replacement opens the document as
  you gave it.
- A `WorkerLost` takes the worker's objects with it: every page, text page or bitmap you held from it raises
  `Stale`. `document.pdf`, `document.pdfium`, `document.text` and `document.render` go on working, in a new
  worker that has opened the document again.
- Each call has the time limit to itself, so a page read in three calls may take three times `timeout_s`. A
  method call is two: reading the method, then calling it.
- A worker over `recycle_mib` is kept while you hold objects from it, until it holds halfway from there to
  `memory_mib`. Then it is replaced between calls, and the objects you held raise `Stale`. If a call runs out of
  memory first, its `MemoryExceeded` says that the worker was kept for your objects.
- An object counts as held until Python frees it. A stored exception or traceback keeps the objects its frames
  used, as IPython's `sys.last_exc` or an error reporter does. Before keeping a worker for your objects,
  pdfguard runs the garbage collector once, which frees those in reference cycles. Let pages go when you are done
  with them.
- `isinstance(page, pypdfium2.PdfPage)` is false. `isinstance(page, pdfguard.Proxy)` is true, and is false of
  anything that was copied. An object you pass in, such as a buffer to save into, reaches the worker as a copy.
- The document is opened with `init_forms()` called, so that form fields are drawn. Leave closing it to
  `document.close()`.
- A bitmap is quicker through `document.render`, which draws into shared memory, than through `page.render()`,
  whose bitmap stays in the worker until `.to_pil()` or `.to_numpy()` copies it back through a pipe.
- `page.render()` keeps a copy of each image smaller than 60 MB that it draws, until the page is closed, so a page
  of many such images holds a copy of every one. Pass `limit_image_cache=True` to keep this to about 100 MiB, as
  `document.render` does.
- `PdfImage.get_bitmap()` decodes the whole image, at the size its data holds. That can be far larger than the
  size the PDF gives, which is what `get_px_size()` returns: PDFium believes a JPEG's own header. To get a JPEG or
  JPEG 2000 image out, `PdfImage.extract("name")` writes its own bytes to `name.jpg` or `name.jp2`
  without decoding them. Other images it decodes as `get_bitmap()` does.

## Many small documents, or a few long ones

Starting a worker is most of what opening a small document costs. `pdfguard.set_spare_workers(2)` keeps two spare
workers from then on: workers started and idle, for the documents opened next. A document takes a spare when it is opened, or when it
replaces a worker it lost, and another starts in its place. A spare also has PDFium find the system's fonts ahead
of time, which the first page with text would otherwise wait for. This is the same work, done ahead on a
processor that would otherwise be idle: it speeds up a loop that reads one document after another, and does
little for a pool of threads that already keeps every processor busy. Each spare holds about 20 MiB, and
`pdfguard.set_spare_workers(0)` ends them.

`pdfguard.open(path, max_workers=4)` lets four threads read one document at once:

```python
with pdfguard.open("long.pdf", max_workers=4) as document, ThreadPoolExecutor(4) as pool:
    bitmaps = list(pool.map(document.render, range(len(document))))
```

The extra workers start when they are first needed. Each opens the document itself and has the limits to
itself, so four workers may hold four times `memory_mib`. `document.pdf` is the first worker's alone. With one
thread reading at a time, every call goes to the first worker, as with `max_workers=1`.

Separate documents already read in parallel from a thread pool, one worker each: a `Document` waits for its
worker without holding the interpreter lock.

## What it is not

- A sandbox. The worker has your process's privileges, and your process trusts what the worker sends back.
  pdfguard keeps a costly or crashing file from taking your process with it, and does nothing against a file
  made to exploit PDFium.
- A way to read a page whose content passes the limits just to load. That page is lost, text and picture both.
  A page that is only too costly to draw may draw smaller, or give a partial bitmap.
- Usable across `os.fork()`. A document raises `RuntimeError` in a process forked after it was opened, and
  closing it there leaves the parent's worker alone: open the file again in the child.

In a container, bitmaps need room in `/dev/shm`, which Docker limits to 64 MB unless told otherwise
(`--shm-size`). An `"rgb"` bitmap of the default `max_pixels` is 48 MB. A render that finds no room there
raises `OSError`, and the document reads on.

## Development

[ARCHITECTURE.md](https://github.com/pmbaumgartner/pdfguard/blob/main/ARCHITECTURE.md) explains how the parts fit together.

```sh
uv run pytest
uv run ruff format --check && uv run ruff check && uv run ty check
uv run scripts/stress.py DIRECTORY_OF_PDFS   # reads every page, checks what pdfguard guarantees, reports outcomes
```
