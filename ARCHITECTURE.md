# How pdfguard works

pdfguard has two sides: the **calling process**, which never imports pypdfium2, and **worker processes**, which
are the only place PDFium runs. They talk over a pipe, one pickled request and reply at a time, and the calling
process watches each request for its deadline and its memory.

## The files

```text
src/pdfguard/
├── __init__.py     # the public names; open = Document
├── _document.py    # Document and Bitmap: what the caller holds
├── _slot.py        # Limits, Slot (one of workers=: the place one worker after another fills), Remote
├── _process.py     # WorkerProcess (start, request, kill), the spare workers that warm() keeps
├── _worker.py      # the worker's main: Server answers requests, Reader opens, draws and reads text
├── _wire.py        # what both sides share: the channel type, the fixed handles, bytes per pixel
├── _errors.py      # PdfError and its subclasses, which pickle across as themselves
├── _footprint.py   # a process's memory as the OS charges it (macOS, Linux, Windows)
└── _cap.py         # MemoryCap: the OS refusing a worker memory past the limit (a job object on Windows)
```

## The layers

```mermaid
flowchart LR
    subgraph caller["calling process (no pypdfium2)"]
        Document -->|"one per worker, up to workers="| Slot
        Remote -->|ask| Slot
        Slot --> WorkerProcess
    end
    subgraph worker["worker process"]
        Server --> Reader
        Server --> objects["objects held by handle<br/>pypdfium2 module, PdfDocument, pages, ..."]
    end
    WorkerProcess <-->|"pipe: pickled request / reply"| Server
    Document -.->|"bitmap pixels"| shm[("shared memory segment")]
    Reader -.->|"draws into"| shm
```

- **Document** picks a free Slot, checks arguments and works out sizes for a bitmap. It holds no worker itself.
- **Slot** owns one worker at a time. It replaces a worker that is lost and gives each call its deadline. It
  also tracks which objects the caller holds from the present worker.
- **WorkerProcess** sends one request and waits for the reply. It kills the worker if the worker passes a limit
  or dies.
- **Server** (in the worker) turns a request into an operation on a held object and pickles what comes of it.

## One call, end to end

`document.text(index)`:

```text
Document.text(index)
  _free_slot()                            # first free Slot, or a new one while there are fewer than workers=
  Slot.reading(index)                     # takes the slot lock; one deadline for the whole call
    _worker(deadline)                     # the last worker, or a replacement (see "Replacing a worker")
      take_worker()                       # a spare from warm(), or a new WorkerProcess
      _read("open", source, password)     # a new worker opens the document first, under the same deadline
  read("text", index, max_text_chars)
    _read → _Request pickles ("call", <Reader handle>, "text", args, {})
    _request
      header = (reply limit, handles the caller has dropped, sizes of the buffers that follow)
      WorkerProcess.request([header + request, *chunks of the buffers], deadline, memory_mib, reply limit + 1 MiB)
      _Reply unpickles the reply → returns the value, or raises the error with error.index = index
```

In the worker:

```text
serve(channel)
  find_fonts()                            # only if no request is waiting yet, i.e. a spare from warm()
  loop: Server.answer(channel)
    read the header: receive the buffers that follow, delete the dropped handles
    Request unpickles (op, *arguments)    # a handle comes out as the object it names
    OPERATIONS[op](*arguments)            # get, set, call, len, iter, getitem, ...
    gives(result)                         # pickle it; objects that must stay become new handles
    PdfiumError → Damaged
    reply longer than the limit → ResultTooLarge, and the new handles are let go
```

A document given as `bytes` goes to each new worker as a `pickle.PickleBuffer`, which `_Request.persistent_id`
sends after the request, straight from `Slot.source`, in messages of at most `CHUNK` (1 MiB). The worker gathers
them into one `ctypes` array it allocates up front, and PDFium opens the document in place there. Neither side
copies it, and the worker's footprint counts it once. (Receiving it as one message would not do: on Python 3.13,
`Connection.recv_bytes` holds a second copy as it reads, and macOS goes on charging the worker for it.)

## Holding a request to its limits

`WorkerProcess.request` is the only place a limit stops a worker:

```text
request(message, deadline, memory_bytes, reply_limit)
  cap.limit(memory_bytes)
  send message
  every 20 ms until a reply is ready
    if footprint(pid) > memory_bytes or cap.has_refused(): kill, raise MemoryExceeded
    if now > deadline:                                    kill, raise TimedOut
  receive at most reply_limit bytes
  if the pipe closed or the reply was too long
    kill, raise MemoryExceeded if cap.has_refused(), else Crashed (with the signal or exit status)
```

On Windows, each worker is in a job object of its own (`MemoryCap`), whose per-process memory limit is
`memory_mib`. The kernel fails any allocation past it, so sampling can't miss memory allocated and freed between
two samples. The worker may crash, raise `MemoryError`, or carry on without the memory. PDFium sometimes skips what
it could not allocate and draws the rest. So the job also posts a message to a completion port, and `has_refused()`
drains it: whatever the worker did, the call raises `MemoryExceeded`. The limit is set at the first request,
not when the worker starts, because a spare from `warm()` has no document, and so no limits, yet. The job is
also set to kill its worker when its last handle closes, so a worker can't outlive the calling process however
that process ends. On macOS and
Linux, `MemoryCap` does nothing. An unprivileged process can't give its child a cgroup there.

Every exception that leaves `request` kills the worker first, so a worker never outlives a failed call.
`Slot._request` then calls `_retire()`, which raises the slot's `generation`, and the next call starts a
new worker. TimedOut, MemoryExceeded and Crashed are the three `WorkerLost` errors.

Three other limits are enforced by size, not by stopping the worker:

| Limit            | Where it is checked                                                         |
| ---------------- | --------------------------------------------------------------------------- |
| `max_result_mib` | The worker stops pickling its reply once it passes the limit in the header.  |
| `max_text_chars` | `Reader.text` counts characters before it extracts any.                     |
| `max_pixels`     | `_pixels()` in the calling process scales the bitmap down before asking.    |

The calling process also reads replies with a cap 1 MiB over the limit. A worker that sends more than that is
treated as broken (`Crashed`).

## Bitmaps through shared memory

A render is two requests to the Reader under one lock and one deadline, so the page cannot change between them:

```mermaid
sequenceDiagram
    participant D as Document.render
    participant S as Slot
    participant W as worker (Reader)
    D->>W: page_size(index)
    W-->>D: (width_pt, height_pt), from the page dictionary
    D->>D: _pixels(): scale, then fit max_pixels
    D->>D: a new SharedMemory of size bytes
    D->>D: _whiten(): fill with 0xFF
    D->>W: render(index, width, height, color, segment name)
    W->>W: FPDFBitmap_CreateEx over the segment, packed rows
    W->>W: FPDF_RenderPageBitmap, then FPDF_FFLDraw for form fields
    W-->>D: None
    D->>D: Bitmap(bytes(segment[:size])), then close and unlink the segment
```

The worker draws straight into the caller's memory, so the pixels never go through the pipe. Because the segment
is white before each render, `partial=True` can still read the segment after a `WorkerLost`: if any byte is not
white, it returns what had been drawn, with `complete=False`. Each render has a segment of its own, released
when it returns, so an open document holds no room in `/dev/shm` between renders.

## Remote objects and handles

The worker keeps its objects in a dict keyed by integer handle. Three handles are fixed (`_wire.py`) and mean the
same object in every worker, so the caller's Remotes for them survive a worker being replaced:

```text
READER = 0   pdfguard's Reader
PDFIUM = 1   the pypdfium2 module          → document.pdfium
PDF    = 2   the open PdfDocument          → document.pdf
FIRST  = 3+  anything else a reply handed out, held by that worker only
```

When the worker pickles a reply, `Reply.persistent_id` keeps some objects in the worker instead of copying them:
modules, generators, bound methods, and anything from `pypdfium2` or `ctypes`. Each becomes a
`(handle, type name)`. If the whole result cannot be pickled, the worker keeps all of it. In the calling process,
`_Reply.persistent_load` turns each handle into a `Remote`:

```text
Remote._pdfguard = _Held(slot, handle, generation or None, type_name)

remote.attr      → "methods" of its type (asked once per type name, cached), then "call" or "get"
remote(...)      → "call"
len, bool, iter, next, [], [] =, del [] → the matching op
```

Arguments are pickled the same way in reverse: `_Request.persistent_id` sends a Remote as its handle. That
handle is checked against the present `generation` first. A Remote from a replaced worker raises `Stale` before
anything is sent.

The caller lets go of handles lazily. A `weakref.finalize` on each Remote only appends `(generation, handle)` to
`_collected`. The next call moves the entries for the present worker to `_dropped`, which the next request's
header carries, and the worker deletes them before it answers. `Slot._live` counts the Remotes still held, which
is what keeps a worker from being recycled out from under them.

## Replacing a worker

`Slot._worker()` runs at the start of every call:

```text
_worker(deadline)
  check()                           # ValueError if closed; RuntimeError in a forked child
  note the Remotes collected since the last call
  if the worker has exited, or (footprint > recycle_mib and the caller holds none of its objects)
    _retire()                       # kill it; generation += 1; every held Remote is now Stale
  if there is no worker
    take_worker()                   # a spare from warm(), or a new process
    open the document in it         # failure here retires the worker too
```

Starting a worker (`WorkerProcess.__init__`) runs `python -P -m pdfguard._worker FD`, passing one end of a
`multiprocessing.Pipe` as an inherited descriptor (or a listed inheritable handle on Windows). The worker is also
given a stdin pipe that nothing writes to. A thread in the worker blocks reading it and calls `os._exit` when it
closes. That way a worker ends with its caller, even in the middle of a PDFium call. The worker ignores SIGINT, so
Ctrl-C stops only the calling process, which then ends the worker itself.

`warm(n)` keeps a deque of spare workers, started and idle. `take_worker()` takes the oldest one still alive and
starts another in its place. `atexit` calls `warm(0)`.

## Several workers for one document

```text
Document._free_slot()               # under a Condition
  loop
    the first Slot in list order that no thread is using, and no call through `pdf` holds
    or, if there is none and there are fewer than workers=, a new Slot (its worker starts on first use)
    or the first Slot that no thread is using, behind the call through `pdf`
    or wait to be notified
```

Searching in list order means a single thread always gets the first Slot. That is the one behind
`document.pdf`, so a single-threaded caller sees the changes it made through `pdf`. Every Slot has its own
worker, lock, generation and limits. `Document.close()` refuses every Slot under the Condition before it waits for
any call to end, so a thread that has a Slot but has not yet read through it finds the document closed.

## Errors across the pipe

- pdfguard's own errors are raised in the worker (`Encrypted`, `Damaged`, `TextTooLong`, `ResultTooLarge`).
  `_errors.py` does not import pypdfium2, so they unpickle in the calling process as themselves.
  `Slot._request` sets `error.index` to the page the call was for.
- A `PdfiumError` becomes `Damaged`. Any other pypdfium2 exception, any exception that carries a pypdfium2
  object or class, and any exception that cannot be pickled, becomes a `RuntimeError` with its type name in the
  message, because unpickling it would import pypdfium2 in the caller. `ErrorCopy.persistent_id` refuses anything of
  pypdfium2's as the error is pickled.
- Other exceptions (`ValueError`, `IndexError`, `ctypes.ArgumentError`, ...) are raised again as they are.
- A `BaseException` that is not an `Exception` ends the worker, and the caller sees `Crashed`.
- `WorkerLost` and its subclasses are raised only in the calling process, by `WorkerProcess.request`.

## Fork safety

`_Resources` records the PID that made it. In a forked child, a Slot's `check()` raises `RuntimeError`, and closing
it there leaves the parent's worker alone. An `os.register_at_fork` hook, `_forget_workers()`, forgets the parent's
spares and closes the child's copies of every worker's channel and stdin pipe, so a worker still ends when the
parent does, even while the child lives on.
