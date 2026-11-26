# pdfguard

Read PDFs with [pypdfium2](https://github.com/pypdfium2-team/pypdfium2) without letting one take your process down.

PDFium is fast and reads nearly every PDF, but it runs inside the process that calls it. A page that needs
2 GB takes it from your process, a crash in PDFium is a crash of your interpreter, and nothing can interrupt a
page that takes a minute. pdfguard runs PDFium in a worker process, one for each open document, and holds it
to a time limit and a memory limit. A page that cannot be read within them raises an exception, and the rest
of the document stays readable.

It gives you page bitmaps, page text and document metadata. It runs on macOS, Linux and Windows and needs
Python 3.13 or later.

```python
import pdfguard

with pdfguard.open("report.pdf") as document:
    document.info  # Info(page_count=3, pdf_version="1.7", metadata={"Title": ...}, tagged=False)
    document.outline()  # [OutlineItem(level=0, title="Summary", page=0), ...]
    document.page_size(0)  # (612.0, 792.0), in points
    document.page_label(0)  # "i"

    for index in range(len(document)):
        try:
            text = document.text(index)
            bitmap = document.render(index, max_edge=1024)  # or dpi=150; color="rgb"
        except pdfguard.PdfError as error:
            ...  # this page only: the next one reads as usual
```

A `Bitmap` has `width`, `height`, `color` and `data`: the rows from the top, without padding, one byte a pixel
for `"gray"` and three for `"rgb"`. The page is drawn on white, with its annotations and form fields.

```python
Image.frombytes("L", (bitmap.width, bitmap.height), bitmap.data)  # Pillow
numpy.frombuffer(bitmap.data, numpy.uint8).reshape(bitmap.height, bitmap.width)
```

## Limits

```python
pdfguard.open(path, limits=pdfguard.Limits(timeout_s=5, memory_mib=512))
```

| Limit            | Default    | When it is passed                                                |
| ---------------- | ---------- | ---------------------------------------------------------------- |
| `timeout_s`      | 10         | The call raises `Timeout`, and the worker is replaced.           |
| `memory_mib`     | 1024       | The call raises `MemoryExceeded`, and the worker is replaced.    |
| `recycle_mib`    | half of it | Between calls, the worker is replaced. No call fails.            |
| `max_pixels`     | 16,000,000 | The bitmap comes back smaller, in the same shape.                |
| `max_text_chars` | 1,000,000  | The call raises `TextTooLong`.                                   |

The time limit covers one call, including a new worker and reopening the document if the call needs them.
Memory is sampled every 20 ms, so a worker can pass the limit by what it allocates in that time before it is
stopped.

## Errors

All are subclasses of `PdfError`, and carry the index of the page as `page`, or `None` if the failure is the
document's.

- `Timeout`, `MemoryExceeded`: a limit was passed.
- `Crashed`: the worker died, which is what a crash in PDFium looks like from here.
- `Encrypted`: the document needs a password (`pdfguard.open(path, password=...)`).
- `Damaged`: PDFium cannot read the document or the page.
- `TextTooLong`: the page has more text than `max_text_chars`.

A file that is missing or unreadable raises the usual `OSError`.

## What it costs

On an 8 GB Apple M1:

- Opening a document starts a worker, which takes about 150 ms. For many small documents this is most of the
  time spent; for long ones it disappears.
- A call to an open document adds 0.04 ms. A bitmap travels through shared memory, so its size adds only the
  copy into `bytes`.
- A `Document` waits for its worker without holding the interpreter lock, so documents read in parallel from
  a thread pool, one worker each.

## What it is not

- A sandbox. The worker has the calling process's privileges. pdfguard keeps a costly or crashing file from
  taking your process with it, and does nothing against a file made to exploit PDFium.
- A way to read a page that is too expensive. That page is lost; pdfguard does not draw part of it or a
  cheaper version of it.
- Safe across `os.fork()`. A forked process must not use the documents its parent has open.

In a container, bitmaps need room in `/dev/shm`, which Docker limits to 64 MB unless told otherwise
(`--shm-size`). A bitmap of the default `max_pixels` in `"rgb"` is 48 MB.

## Development

```sh
uv run pytest
uv run ruff format --check && uv run ruff check && uv run ty check
uv run scripts/soak.py DIRECTORY_OF_PDFS --jobs 6   # reads every page, reports outcomes and leftovers
```
