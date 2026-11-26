# pdfguard

Read PDFs with [pypdfium2](https://github.com/pypdfium2-team/pypdfium2) without letting one take your process down.

PDFium is fast and reads nearly every PDF, but it runs inside the process that calls it. A page that needs
2 GB takes it from your process, a crash in PDFium is a crash of your interpreter, and nothing can interrupt a
page that takes a minute. pdfguard runs PDFium in a worker process, one for each open document, and holds it
to a time limit and a memory limit. A page that cannot be read within them raises an exception, and the rest
of the document stays readable.

It has two methods of its own, for page bitmaps and page text, and gives you the rest of pypdfium2 as it is,
running in the worker. It runs on macOS, Linux and Windows and needs Python 3.13 or later.

```python
import pdfguard

with pdfguard.open("report.pdf") as document:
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

- A call that fails with `Timeout`, `MemoryExceeded` or `Crashed` takes the worker's objects with it: every
  page, text page or bitmap you held from it raises `Lost`. `document.pdf`, `document.pdfium`, `document.text`
  and `document.render` go on working, in a new worker that has opened the file again. Changes you had made to
  the document in memory are not in it.
- Each call has the time limit to itself, so a page read in three calls may take three times `timeout_s`.
- A worker is not replaced for `recycle_mib` while you hold objects from it. Let pages go when you are done
  with them.
- `isinstance(page, pypdfium2.PdfPage)` is false, and an object you pass in, such as a buffer to save into,
  reaches the worker as a copy.
- The document is opened with `init_forms()` called, so that form fields are drawn. Leave closing it to
  `document.close()`.
- A bitmap is quicker through `document.render`, which draws into shared memory. See the costs below.

## Limits

```python
pdfguard.open(path, limits=pdfguard.Limits(timeout_s=5, memory_mib=512))
```

| Limit            | Default    | When it is passed                                                               |
| ---------------- | ---------- | ------------------------------------------------------------------------------- |
| `timeout_s`      | 10         | The call raises `Timeout`, and the worker is replaced.                          |
| `memory_mib`     | 1024       | The call raises `MemoryExceeded`, and the worker is replaced.                   |
| `recycle_mib`    | half of it | Between calls, the worker is replaced if you hold nothing of it. No call fails. |
| `max_pixels`     | 16,000,000 | `document.render` gives a smaller bitmap, in the same shape.                    |
| `max_text_chars` | 1,000,000  | `document.text` raises `TextTooLong`.                                           |
| `max_result_mib` | 64         | A call on pypdfium2's API raises `ResultTooLarge`. The worker stays.            |

The time limit covers one call, including a new worker and reopening the document if the call needs them.
Memory is sampled every 20 ms, so a worker can pass the limit by what it allocates in that time before it is
stopped. A worker's memory is what its system charges the process with: the physical footprint on macOS,
resident and swapped memory on Linux, the commit charge on Windows.

## Errors

All are subclasses of `PdfError`. From `document.text` and `document.render` they carry the index of the page
as `page`; from anything else `page` is `None`.

- `Timeout`, `MemoryExceeded`: a limit was passed.
- `Crashed`: the worker died, which is what a crash in PDFium looks like from here.
- `Encrypted`: the document needs a password (`pdfguard.open(path, password=...)`).
- `Damaged`: PDFium cannot read the document or the page. A `PdfiumError` from a call on pypdfium2's API
  arrives as this.
- `TextTooLong`: the page has more text than `max_text_chars`.
- `ResultTooLarge`: a call on pypdfium2's API gave back more than `max_result_mib`.
- `Lost`: the object was in a worker that has since been replaced.

A file that is missing or unreadable raises the usual `OSError`. Any other exception from a call on
pypdfium2's API, such as a `ValueError` or a `ctypes.ArgumentError` for a bad argument, is raised in your
process as it was in the worker.

## What it costs

On an 8 GB Apple M1:

- Opening a document starts a worker, which takes about 140 ms. For many small documents this is most of the
  time spent; for long ones it disappears.
- A call adds about 0.06 ms, on either API. A page's text is one call through `document.text` and three
  through pypdfium2's API.
- `document.render` draws into shared memory, so a bitmap's size adds only the copy into `bytes`. A 23 MB
  bitmap of a simple page takes 6 ms that way and 63 ms as `page.render(scale=4).to_pil()`, which copies the
  image through a pipe. One of 1024 pixels in gray takes 0.4 ms and 1.7 ms.
- A `Document` waits for its worker without holding the interpreter lock, so documents read in parallel from
  a thread pool, one worker each.

## What it is not

- A sandbox. The worker has the calling process's privileges, and the calling process trusts what the worker
  sends back. pdfguard keeps a costly or crashing file from taking your process with it, and does nothing
  against a file made to exploit PDFium.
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
