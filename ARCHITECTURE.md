# How pdfguard works

pdfguard has two sides: the **calling process**, which never imports pypdfium2, and **worker processes**, which
are the only place PDFium runs. They talk over a pipe, one pickled request and reply at a time, and a watchdog
thread in the calling process watches each request for its deadline and its memory.

## Why it is built this way

PDFium can hang on a bad file, take memory without end, or crash, and the only sure way to stop it is to kill the
process it runs in. The rest follows from that:

1. **Only a worker loads PDFium**, so nothing it sends back may need pypdfium2 to be unpickled.
2. **A worker is disposable.** Another can be given the document at any call, so what the caller keeps either
   outlives a worker (a page's index, a `Bitmap`'s bytes, `document.pdf`) or raises `Stale`.
3. **One place stops a worker for its deadline or its memory:** `WorkerProcess.request` and its watchdog. Every
   exception that leaves it has killed the worker first.
4. **A call has one worker and one deadline.** No other call's request reaches that worker until the call ends.
5. **Nothing is retried.** A lost worker fails its call, and the next call starts another.

## The words

| Word       | What it means here                                                                                      |
| ---------- | ------------------------------------------------------------------------------------------------------- |
| call       | One thing the caller does: `Document.text`, `Document.render`, or one operation on a `Proxy`.           |
| request    | One message to a worker and its reply. A call makes one to three: `open` in a new worker, then its own. |
| Slot       | A place for one of a document's workers. Workers come and go, and the Slot stays.                       |
| claim      | A call's lock on a Slot while it runs: a worker answers one request at a time, so calls take turns.     |
| handle     | The integer a worker keeps an object under, by which the calling process names it.                      |
| Proxy      | The calling process's stand-in for an object that stays in the worker. What is done to it runs there.   |
| generation | Which of a Slot's workers is the present one. A `Proxy` from an earlier one is `Stale`.                 |
| lost       | A worker ended by a request: it passed a limit, died, or sent an unreadable reply. The call fails.      |
| recycled   | A worker replaced as a call starts, because it holds more than it may be kept with. No call fails.     |
| retired    | What a Slot does to a worker it will not use again: ends it, and raises `generation`.                   |
| spare      | A worker started ahead of any document, kept by `set_spare_workers()` for the next one.                 |

## The files

```text
src/pdfguard/
├── __init__.py     # the public names; open = Document
├── _document.py    # Document and Bitmap: what the caller holds
├── _slot.py        # Limits; Claims; Slot, one per worker a document may run, refilled when its worker is lost; Proxy
├── _process.py     # WorkerProcess (start, request, kill), the spare workers that set_spare_workers() keeps
├── _worker.py      # the worker's main: _Server answers requests, _Reader opens, draws and reads text
├── _wire.py        # what both sides share: the channel type, the fixed handles, bytes per pixel
├── _errors.py      # PdfError and its subclasses, which pickle across as themselves
├── _footprint.py   # a process's memory as the OS charges it (macOS, Linux, Windows)
└── _cap.py         # MemoryCap: the OS refusing a worker memory past the limit (a job object on Windows)
```

## The layers

```mermaid
flowchart TD
    subgraph caller["calling process (no pypdfium2)"]
        Document -->|"one per worker, up to max_workers="| Slot
        Proxy -->|ask| Slot
        Claims -.->|"lets one call at a time have a"| Slot
        Slot -->|"a spare, or a new one"| WorkerProcess
        WorkerProcess --> watchdog["its watchdog thread"]
    end
    subgraph worker["worker process"]
        server["_Server"] --> reader["_Reader"]
        server --> objects["objects kept by handle<br/>pypdfium2 module, PdfDocument, pages, ..."]
    end
    WorkerProcess <-->|"pipe: pickled request / reply"| server
    watchdog -.->|"kills the worker past a limit"| server
    Document -.->|"bitmap pixels"| shm[("shared memory segment")]
    reader -.->|"draws into"| shm
```

- **Document** claims a Slot that no other call has, checks arguments and works out sizes for a bitmap. It holds no
  worker itself. Its first call, as it opens, asks the first worker for the page count, which `len()` then answers
  from without a worker.
- **Slot** owns one worker at a time. It replaces a worker that is lost and gives each call its deadline. It
  also tracks which objects the caller holds from the present worker.
- **WorkerProcess** sends one request and waits for the reply, while its watchdog kills the worker if the worker
  passes a limit. A worker that dies fails the request too.
- **_Server** (in the worker) turns a request into an operation on a kept object and pickles what comes of it.

## One call, end to end

`document.text(index)`:

```text
Document.text(index)
  _claim_slot()                          # the first Slot no call has, or a new one, up to max_workers=
  Slot.reading(index)                    # one deadline for the whole call, from here; its PdfErrors get index
    _ready_worker(deadline)              # the last worker, or a replacement (see "Replacing a worker")
      take_worker()                      # a spare from set_spare_workers(), or a new WorkerProcess
      _read("open", source, password)    # a new worker opens the document first, under the same deadline
  read("text", index, max_text_chars)    # what Slot.reading yields: _read, bound to this worker and deadline
    _read                                # the request ("call", <_Reader handle>, "text", arguments, {})
      _request                           # pickles it behind its header (see "On the wire")
        WorkerProcess.request(messages, deadline, memory limit, read limit)
        _ReplyUnpickler                  # returns the value, or raises the error
```

In the worker, `_serve` loops on `_Server.answer`: it reads the header, unpickles the request (`_RequestUnpickler`
turns each handle into the object it names), runs the operation it names (`_OPERATIONS[op]`), and pickles what
comes of it. A reply over its limit becomes `ResultTooLarge`, and the handles made for it are let go. A worker with
no request waiting as it starts, which is usually a spare, first has PDFium find the system's fonts
(`_find_fonts()`).

### On the wire

A request is one message, followed by the bytes of each buffer it names, and a reply is one message:

```text
calling process → worker
  message 1      pickle(header) + pickle(request)
                   header  = (reply limit, handles the caller has dropped, size of each buffer that follows)
                   request = (op, *arguments)
                     # a Proxy goes as its handle, a PickleBuffer as its place among the buffers
  messages 2…    each buffer, in messages of at most CHUNK (1 MiB)

worker → calling process
  one message    pickle(("ok", value)) or pickle(("raise", error, traceback)), in at most the reply limit
                   # an object that stays in the worker goes as (handle, type name), and comes out as a Proxy
```

The header is a pickle of its own, ahead of the request, so the worker has the reply limit and the dropped handles
even when the request cannot be unpickled. The reply limit depends on what the request asks: see
[Limits by size](#limits-by-size).

A document given as `bytes` goes to each new worker as such a buffer (`Slot._ready_worker` wraps it in a
`pickle.PickleBuffer`), with no second copy on either side. `_request` sends it straight from `Slot.source`. The
worker allocates one `ctypes` array of its size up front and receives the messages into it, and PDFium opens the
document in place there, so the worker's footprint counts it once. (Receiving it as one message would not do: on
Python 3.13, `Connection.recv_bytes` holds a second copy as it reads, and macOS goes on charging the worker for
it.)

## Holding a request to its limits

`WorkerProcess.request` and its watchdog are the only place a limit stops a worker. The limits hold from the
first byte sent to the last byte received, so a worker that stops reading the request, or stops writing its
reply, is stopped on time too:

```text
request(messages, deadline, memory_bytes, read_limit)
  _cap.limit(memory_bytes)
  watch (deadline, memory_bytes)          # starts the watchdog thread if it is not running
  send messages, then receive at most read_limit bytes, blocking
  unwatch: the limit the watchdog found passed, or one passed by now → raise it
  if the pipe closed or the reply was too long
    raise MemoryExceeded if _cap.has_refused(), else Crashed (with the signal or exit status)
  any exception: kill

_watchdog, every 20 ms while a request is watched
  if footprint(pid) > memory_bytes:                      record MemoryExceeded, kill
  if _cap.has_refused():                                 record MemoryExceeded, kill
  if now > deadline:                                     record TimedOut, kill
                                          # the killed worker closes the pipe, which ends a blocked send or receive
```

The last look, at `unwatch`, is what holds a reply that comes before the next sample to the limits. The
watchdog thread ends with its worker, or once no request has come for a second (`_IDLE_S`), so that a process
holding only spares or idle documents has no thread of pdfguard's when it forks.

A call that needs a new worker has two deadlines, each `timeout_s` long: one for `take_worker()` and the `open`
request, from once the call has claimed its Slot, and the call's own, from once the worker is ready. Time spent
waiting for another thread's call on the same Slot is not counted.

Every exception that leaves `request` kills the worker first, so a worker never outlives a failed call.
`Slot._request` then retires it (see [Replacing a worker](#replacing-a-worker)), and the next call starts a new
worker. TimedOut, MemoryExceeded and Crashed are the three `WorkerLost` errors.

### Memory on Windows

Each worker is in a job object of its own (`MemoryCap`), whose per-process memory limit is `memory_mib`. The kernel
fails any allocation past it, so the limit holds even for memory allocated and freed between two samples.

A refused allocation doesn't reliably stop the worker. It may crash, raise `MemoryError`, or carry on: PDFium
sometimes skips what it could not allocate and draws the rest of the page. So pdfguard doesn't rely on what the
worker does. The job posts a message to a completion port at a refusal, `has_refused()` drains the port, and
a refusal found there makes the call raise `MemoryExceeded`, even if the worker went on to send a reply.

The cap is what Windows guarantees, not the message, whose
[delivery is not guaranteed](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_associate_completion_port#remarks).
A worker that carries on after a refusal whose message never came answers as if nothing had happened, perhaps
with a page drawn without what it could not allocate, and the call raises nothing.

The limit is set at the first request, not when the worker starts, because a spare from `set_spare_workers()` has no document,
and so no limits, yet. The job also kills its worker when its last handle closes, so a worker can't outlive the
calling process however that process ends.

### Memory on macOS and Linux

`MemoryCap` does nothing there (an unprivileged process can't give its child a cgroup). Sampling the footprint
every 20 ms is the only memory limit, so a worker can pass it by whatever it allocates between two samples.

On Linux, the system or a container can still run out of memory: a worker passes its limit between two samples, or
the container has less than its workers are allowed between them. The kernel then kills the process that holds the
most, which may be the calling one. So a worker, as it starts, writes 1000 to `/proc/self/oom_score_adj`
(`_end_first_when_memory_runs_out`). That is the highest value: the kernel kills this process before any other, and
setting it needs no privilege. The calling process lives, and the call the worker was answering raises `Crashed`.
This does not help where a container is set to be killed whole (`memory.oom.group`).

### Limits by size

Three other limits are enforced by size, not by stopping the worker:

| Limit            | Where it is checked                                                                                  |
| ---------------- | ---------------------------------------------------------------------------------------------------- |
| `max_result_mib` | A call through `pdf` or `pdfium` sends it as the reply limit. The worker stops pickling past it.     |
| `max_text_chars` | `_Reader.text` counts characters before it extracts any.                                             |
| `max_pixels`     | `_bitmap_size()` in the calling process scales the bitmap down before asking.                        |

`text` and `render` go to pdfguard's own reader, whose replies are bounded by `max_text_chars` instead:
their reply limit is 4 bytes a character plus 1 MiB. Whichever the limit, the calling process reads at most 1 MiB
past it, its read limit (room for the `ResultTooLarge` error). A worker that sends more than that is treated as
broken (`Crashed`).

## Bitmaps through shared memory

A render is two requests to the reader while the call has claimed the Slot, under one deadline. No other call on
the Slot, such as one through `pdf` that resizes or deletes the page, can come between them:

```mermaid
sequenceDiagram
    participant D as Document.render
    participant W as worker (_Reader)
    D->>W: page_size(index)
    W-->>D: (width_pt, height_pt), from the page dictionary
    D->>D: _bitmap_size(): scale, then fit max_pixels
    D->>D: _white_segment(): a new SharedMemory of size bytes (on Linux, posix_fallocate its room), filled with 0xFF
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

On Linux, `/dev/shm` is tmpfs, which finds room for a page only when it is first written, and a write that finds
none is a SIGBUS in the process that made it, the caller's own when it whitens the segment. So the room for every
page is taken with `posix_fallocate` before the segment is touched: a full `/dev/shm` raises `OSError` from
`render`, and the document reads on.

### What an image costs

PDFium usually decodes an image while it draws it, one row at a time. A large image then costs little more memory
than the bitmap it is drawn into. Two things make PDFium keep a whole decoded copy instead:

- `FPDF_GRAYSCALE` copies each image to turn it gray before drawing it. The worker leaves it out: drawing into a
  gray bitmap gives gray anyway (`_FORMATS` in `_worker.py`).
- The page's image cache keeps a copy of each image that decodes to less than 60,000,000 bytes. Larger images are
  not cached. `FPDF_RENDER_LIMITEDIMAGECACHE` trims the cache to 100 MiB while the page is drawn, so a render
  holds about that much at most. Without the flag, the cache grows with every such image on the page.

The worker closes the page after each render, and that frees the cache. The allocator may keep the freed memory to
reuse, so it still counts in the worker's footprint. That is one reason a worker can pass `recycle_mib` and be
replaced.

PDFium can decode a JPEG at 1/2, 1/4 or 1/8 of its size when the output is that much smaller. It does so only if
the JPEG's width and height are whole multiples of its block size, usually 8 or 16 pixels. Any other JPEG is
decoded at full size. Streamed row by row, that costs time rather than memory, and `timeout_s` bounds it.

## Proxies and handles

`document.text` and `document.render` give values that are copied to the calling process. `document.pdf` gives the
rest of pypdfium2, whose objects cannot be: each wraps a pointer into PDFium's memory in the worker, and unpickling
one would load PDFium in the calling process. So the worker keeps such an object and sends back a number for it,
its handle, and the calling process holds a `Proxy`, which passes on to the worker whatever is done to it.

The worker keeps its objects in a dict keyed by integer handle. Three handles are fixed (`_wire.py`) and mean the
same object in every worker, so the caller's Proxies for them survive a worker being replaced:

```text
READER = 0   pdfguard's _Reader
PDFIUM = 1   the pypdfium2 module          → document.pdfium
PDF    = 2   the open PdfDocument          → document.pdf
FIRST  = 3+  anything else a reply handed out, kept by that worker only
```

When the worker pickles a reply, `_ReplyPickler.persistent_id` keeps some objects in the worker instead of copying
them: modules, generators, bound methods, and anything from `pypdfium2` or `ctypes`. Each becomes a
`(handle, type name)`. If the whole result cannot be pickled, the worker keeps all of it. In the calling process,
`_ReplyUnpickler.persistent_load` turns each handle into a `Proxy`.

A Proxy has one attribute of its own, `_pdfguard`, a `_Location(slot, handle, generation, type_name)` whose
`generation` is None for a fixed handle. Everything else done to it goes to the worker as an op: `get`, `set`,
`call`, `bool`, `len`, `iter`, `next`, `getitem`, `setitem` or `delitem`. `with` calls `__enter__` and `__exit__`,
and reading a method gives a Proxy for the bound method, kept by that worker.

Arguments are pickled the same way in reverse: `_RequestPickler.persistent_id` sends a Proxy as its handle. That
handle is checked against the present `generation` first. A Proxy from a replaced worker raises `Stale` before
anything is sent.

The caller lets go of handles lazily, because a finalizer can run at any moment, in any thread, even while another
request holds the pipe. So a `weakref.finalize` on each Proxy only appends `(generation, handle)` to `_collected`.
The next call (`_count_collected()`) moves the entries for the present worker to `_dropped`, which the next
request's header carries, and the worker deletes them before it answers. `Slot._live_proxies` counts the Proxies
still held, which is what keeps a worker from being recycled out from under them.

## Replacing a worker

A Slot is filled by one worker after another:

```mermaid
stateDiagram-v2
    [*] --> empty: Slot made
    empty --> opening: a call needs a worker, take_worker()
    opening --> ready: the document is open
    opening --> empty: it could not be opened
    ready --> busy: a request
    busy --> ready: its reply, a value or an error to raise
    busy --> empty: lost (TimedOut, MemoryExceeded or Crashed)
    ready --> empty: the next call finds it exited, or over its keep limit and not kept for Proxies
    ready --> [*]: Document.close()
```

Every arrow back to `empty` is `Slot._retire()`, which ends the worker and raises the Slot's `generation`, once for
each worker (a Slot between workers has none to retire). From then on, a Proxy for one of that worker's objects
raises `Stale`.

`Slot._ready_worker()` runs at the start of every call. It asks `claims.check_usable()` (ValueError if the document
is closed, RuntimeError in a forked child), then keeps the present worker (`_keeps()`) if that has not exited and
holds at most its keep limit. Otherwise it retires it and takes another, which opens the document.

A worker over its keep limit is still kept while the caller holds Proxies of it, up to halfway from the keep limit
to `memory_mib`. A Proxy the caller has dropped may sit in a reference cycle, which only the garbage collector
frees. So the first time a worker would be kept for Proxies, `_keeps()` runs `gc.collect()` and counts again.
If the worker then runs out of memory, `_request` adds to the `MemoryExceeded` how many Proxies it was kept for.

Normally the keep limit is `recycle_mib`. One case needs a higher limit. To load a page, PDFium first reads every
page before it and keeps them in memory. A worker reading near the end of a long document therefore holds a lot of
memory, and any new worker would soon hold just as much. Replacing it would only make every call reopen the document
and reload those pages.

`_keeps()` recognises this case after a new worker's first call. If the worker replaced one that held too much, and
it is itself already over `recycle_mib`, its keep limit is raised to halfway between what it holds and `memory_mib`.

Starting a worker (`WorkerProcess.__init__`) runs `python -P -m pdfguard._worker FD`, passing one end of a
`multiprocessing.Pipe` as an inherited descriptor (or a listed inheritable handle on Windows). The worker is also
given a stdin pipe that nothing writes to. A thread in the worker blocks reading it and calls `os._exit` when it
closes. That way a worker ends with its caller, even in the middle of a PDFium call. The worker ignores SIGINT, so
Ctrl-C stops only the calling process, which then ends the worker itself.

`set_spare_workers(n)` keeps a deque of spare workers, started and idle. `take_worker()` takes the oldest one still alive and
starts another in its place. `atexit` calls `set_spare_workers(0)`.

## Several workers for one document

A worker answers one request at a time, on one pipe, so a call claims its Slot while it runs, and the calls on a
Slot take turns. In the usual words, a document's Slots are a pool, and to claim one is to acquire it. A lock on
each Slot would not do: `text` and `render` want whichever Slot is free, and a thread cannot wait on several locks
at once. So one `Claims` per document, shared by all its Slots, keeps the only account of which Slots are claimed
and whether the document is closed, under its own Condition. `text` and `render` claim any Slot through
`_claim_slot()`. A call through `pdf` or `pdfium` always goes to the first Slot, and waits in `Slot._claim()` for
that one. Both go through `Claims.claim(pick)`:

```text
Claims.claim(pick)                  # under the Condition
  until pick(claimed) gives a Slot, wait to be notified; check_usable() before each pick
    Document._free_slot             # the first Slot in list order that is not claimed, or, if there is none
                                    # and there are fewer than max_workers=, a new Slot (its worker starts on first use)
    Slot._claim                     # this Slot, if it is not claimed
  on leaving: remove it from claimed, notify_all   # some wait for this Slot, others for any
```

A read waiting for a Slot is never parked behind one claimed Slot while another Slot is let go.

Searching in list order means a single thread always gets the first Slot, the one behind `document.pdf`, so a
document read by one thread at a time never starts a second worker. Every Slot has its own worker and generation,
and each worker gets the full limits. `Document.close()` calls `Claims.close()`, which marks the document closed
and wakes every thread waiting on the Condition before it waits for the calls to end, so a thread that has a Slot
but has not yet read through it finds the document closed. Only then does it end each Slot's worker.

## Errors across the pipe

- pdfguard's own errors are raised in the worker (`Encrypted`, `Damaged`, `TextTooLong`, `ResultTooLarge`).
  `_errors.py` does not import pypdfium2, so they unpickle in the calling process as themselves.
  `Slot.reading` sets `error.index` to the page the call was for, whichever of its requests failed, opening the
  document in a new worker included.
- A `PdfiumError` becomes `Damaged`. Any other pypdfium2 exception, any exception that carries a pypdfium2 object
  or class, and any exception that cannot be pickled, becomes a `RuntimeError` with its type name in the message,
  because unpickling it would import pypdfium2 in the caller. `_ErrorPickler.persistent_id` refuses anything of
  pypdfium2's as the error is pickled.
- Other exceptions (`ValueError`, `IndexError`, `ctypes.ArgumentError`, ...) are raised again as they are.
- An error that is not a `PdfError` also brings its traceback from the worker, as text, so the caller can see where
  it was raised. `Slot._request` sets it as the error's `__cause__` (a `_WorkerTraceback`), which Python prints
  above the caller's own traceback, as it does for an error from the standard library's process pools. A `PdfError`
  brings none: it reports on the document, and where the worker raised it adds nothing.
- A `BaseException` that is not an `Exception` ends the worker, and the caller sees `Crashed`.
- `WorkerLost` and its subclasses are raised only in the calling process, by `WorkerProcess.request`.

## Fork safety

`Claims` and `_Resources` each record the PID that made them. In a forked child, `Claims.check_usable()` raises
`RuntimeError`, and closing the document there leaves the parent's workers alone. `Claims.claim()` asks it before
taking the Condition, and `Claims.close()` there only marks the document closed, without the Condition: a Slot a
parent thread had claimed at the fork is never let go in the child, and the parent may have held the lock. An
`os.register_at_fork` hook, `_forget_workers()`, forgets the parent's spares and closes the child's copies of every
worker's channel and stdin pipe, so a worker still ends when the parent does, even while the child lives on.

## Naming

The public API is `__all__` in `__init__.py`, and nothing else. Every other module's name starts with an
underscore. Inside those modules, a leading underscore says how far a name reaches, so that a name with one can be
changed by reading only its module or its class:

- A module-level name (a function, class, constant or global) starts with an underscore if no other module in
  the package uses it. Only the package's own code counts: `tests/` and `scripts/` may use underscored names.
- A method or attribute of an internal class starts with an underscore if nothing outside its class uses it. A
  method the calling process calls by name in the worker, such as `_Reader.text`, is used outside.
- On a public class, everything that is not part of the documented API starts with an underscore, even what other
  modules use, such as `Proxy._pdfguard`.
- Names that Python or a base class fixes, such as dunders and `persistent_id`, stay as they are.

A name that gains a use outside its module or class loses its underscore, and one that loses its last such use
gains one.
