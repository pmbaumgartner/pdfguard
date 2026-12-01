"""A document read through one worker after another: its limits, the slot that holds the worker and the
objects the caller holds from it, and the proxies that stand for those objects.

Nothing here imports pypdfium2, so PDFium is never loaded into the calling process.
"""

import gc
import io
import math
import os
import pickle
import threading
import time
import weakref
from collections import deque
from collections.abc import Callable, Generator, Set
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import Any, NamedTuple, override

from pdfguard._errors import MemoryExceeded, PdfError, Stale
from pdfguard._process import WorkerProcess, take_worker
from pdfguard._wire import CHUNK, READER

_MIB = 2**20
_STALE = "the object was in a worker that is gone; get it again from the document"


@dataclass(frozen=True, kw_only=True)
class Limits:
    """What reading one document may cost.

    A call is one thing the caller does: `Document.text`, `Document.render`,
    or one operation on a `Proxy`. It can make several requests of the
    worker, each a message and its reply, such as having a new worker open
    the document first.

    `timeout_s` is the longest any one call may take, from when its worker is
    ready for it to when the last byte of its answer has arrived, and
    `memory_mib` the most its worker process may hold; a call that passes
    either fails, and the worker is replaced. A call that needs a new worker
    first gives it `timeout_s` of its own to start and open the document, so
    it may take twice as long. A call waiting for another thread's call to
    end, to have the worker, is not yet counted. Windows refuses the worker any memory past the limit;
    elsewhere memory is sampled, so a worker can pass the limit by what it
    allocates between two samples before it is stopped.

    A worker keeps some memory from every page it has read. Between calls, one
    holding more than `recycle_mib` (half of `memory_mib` unless given, and
    less than it) is replaced, so a long document doesn't creep up to the
    limit. One whose objects the caller still holds is kept until it holds
    halfway from its keep limit to `memory_mib`, and then replaced, which
    makes those objects `Stale`. A worker
    that replaced one this way and holds more than `recycle_mib` after its
    own first call, as one does that has looked up a page far into a long
    document, holds what any new one would: it is kept until it holds halfway
    from there to `memory_mib`.

    `max_pixels` bounds a bitmap from `Document.render`: a render that asks
    for more gets a smaller bitmap of the same shape. `max_text_chars` bounds
    the text of a page from `Document.text`: a page with more fails.
    `max_result_mib` bounds what one call on pypdfium2's own API may copy back
    from the worker: a call that gives more fails.
    """

    timeout_s: float = 10.0
    memory_mib: int = 1024
    recycle_mib: int | None = None
    max_pixels: int = 16_000_000
    max_text_chars: int = 1_000_000
    max_result_mib: int = 64

    def __post_init__(self) -> None:
        for name in ("memory_mib", "recycle_mib", "max_pixels", "max_text_chars", "max_result_mib"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, int):
                raise TypeError(f"{name} must be an int")
        for name in ("timeout_s", "memory_mib", "max_pixels", "max_text_chars", "max_result_mib"):
            if not getattr(self, name) > 0:
                raise ValueError(f"{name} must be positive")
        if not math.isfinite(self.timeout_s):
            raise ValueError("timeout_s must be finite")  # a call that could last forever would hold no limit
        if self.recycle_mib is not None and not 0 < self.recycle_mib < self.memory_mib:
            # At memory_mib or over, the memory limit would always stop the worker first.
            raise ValueError("recycle_mib must be positive and less than memory_mib")


class _WorkerTraceback(Exception):
    """The traceback an error had in its worker, as text. The error has it as its cause when it is raised again
    here, so that it prints above this process's own, as the standard library's process pools print theirs."""

    @override
    def __str__(self) -> str:
        return f'\n"""\n{self.args[0]}"""'


class _Resources:
    """What a slot holds outside this process: its worker, so it can be ended
    when the slot is collected without having been closed."""

    def __init__(self) -> None:
        self.worker: WorkerProcess | None = None
        self.owner_pid = os.getpid()  # a forked process has only a copy of it

    def close(self) -> None:
        if os.getpid() != self.owner_pid:
            return  # the worker is the parent's, which goes on using it
        worker, self.worker = self.worker, None
        if worker is not None:
            worker.kill()


class _Location(NamedTuple):
    """Where the object behind a `Proxy` is."""

    slot: "Slot"
    handle: int
    generation: int | None  # which of the slot's workers has it; None for an object under a fixed handle
    type_name: str


class Proxy:
    """What the caller holds for an object in a document's worker: the pypdfium2
    module, the document as pypdfium2 has it, or anything a call on those gave
    back that could not be copied here. `isinstance(value, pdfguard.Proxy)`
    tells it from a copy.

    Reading an attribute, setting one, calling, indexing and iterating all
    happen in the worker, each as one call within the document's limits.
    """

    __slots__ = ("__weakref__", "_pdfguard")
    # The one attribute read here instead of in the worker, so named that it shadows none of the object's own.
    _pdfguard: _Location

    def __init__(self, location: _Location) -> None:
        object.__setattr__(self, "_pdfguard", location)

    @override
    def __repr__(self) -> str:
        return f"<{self._pdfguard.type_name} in a pdfguard worker>"

    def __getattr__(self, name: str) -> Any:
        # Python looks special methods up on the type, never here: the ones passed on are those defined below.
        if name == "_pdfguard" or (name.startswith("__") and name.endswith("__")):
            raise AttributeError(name)
        return _ask(self, "get", name)

    @override
    def __setattr__(self, name: str, value: Any) -> None:
        _ask(self, "set", name, value)

    def __call__(self, *arguments: Any, **keywords: Any) -> Any:
        return _ask(self, "call", None, arguments, keywords)

    def __enter__(self) -> Any:
        return _ask(self, "call", "__enter__", (), {})

    def __exit__(self, *exception: object) -> Any:
        # An exception and its traceback cannot be copied to the worker: it learns only that the block ended.
        try:
            return _ask(self, "call", "__exit__", (None, None, None), {})
        except Stale:
            if exception[0] is None:
                raise
            # The block's own error may be what lost the worker, and is the one to raise.
            return False

    def __bool__(self) -> bool:
        return _ask(self, "bool")

    def __len__(self) -> int:
        return _ask(self, "len")

    def __iter__(self) -> Any:
        return _ask(self, "iter")

    def __next__(self) -> Any:
        return _ask(self, "next")

    def __getitem__(self, key: Any) -> Any:
        return _ask(self, "getitem", key)

    def __setitem__(self, key: Any, value: Any) -> None:
        _ask(self, "setitem", key, value)

    def __delitem__(self, key: Any) -> None:
        _ask(self, "delitem", key)


def _ask(proxy: Proxy, op: str, *arguments: Any) -> Any:
    """What the worker answers to the operation `op` on the object behind `proxy`."""
    return proxy._pdfguard.slot.ask(op, proxy, *arguments)


class _RequestPickler(pickle.Pickler):
    """Pickles a request: a `Proxy` goes in as the worker's handle to its object, and a `pickle.PickleBuffer` as
    the place of its bytes among `buffers`, which are sent after the request."""

    def __init__(self, file: io.BytesIO, slot: "Slot") -> None:
        super().__init__(file, protocol=5)
        self._slot = slot
        self.buffers: list[memoryview] = []

    @override
    def persistent_id(self, obj: object) -> int | tuple[str, int] | None:
        if type(obj) is pickle.PickleBuffer:
            self.buffers.append(obj.raw())
            return "buffer", len(self.buffers) - 1
        if type(obj) is not Proxy:
            return None
        location = obj._pdfguard
        if location.slot is not self._slot:
            raise ValueError("the object belongs to another document")
        if location.generation is not None and location.generation != self._slot.generation:
            raise Stale(_STALE)
        return location.handle


class _ReplyUnpickler(pickle.Unpickler):
    """Unpickles a reply: a handle comes out as a `Proxy` for the object the worker keeps under it."""

    def __init__(self, file: io.BytesIO, slot: "Slot") -> None:
        super().__init__(file)
        self._slot = slot

    @override
    def persistent_load(self, pid: tuple[int, str]) -> Proxy:
        return self._slot.proxy(*pid)


class Claims:
    """The one account of which of a document's slots a call has claimed, and of whether the document is closed,
    shared by every slot of the document. A call claims a slot while it runs, so the calls on a slot take turns."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._claimed: set[Slot] = set()
        self._closed = False
        self._owner_pid = os.getpid()  # a forked process has only a copy of it

    def check_usable(self) -> None:
        """Raise unless the document can be read: ValueError once it is closed, RuntimeError in a process forked
        after it was opened."""
        if self._closed:
            raise ValueError("the document is closed")
        if os.getpid() != self._owner_pid:
            # Its workers and the pipes to them are the parent's, which would read the replies meant for this process.
            raise RuntimeError("the document was opened in the process this one was forked from: open it again here")

    @contextmanager
    def claim(self, pick: Callable[[Set["Slot"]], "Slot | None"]) -> Generator["Slot"]:
        """The slot that `pick` gives, claimed for this call alone. `pick` is given the claimed slots, and is asked
        again each time one is let go, until it gives one: the document may have been closed while this thread
        waited."""
        # First without the lock: in a process forked while a thread of the parent's held it, it is never let go.
        self.check_usable()
        with self._condition:
            while True:
                self.check_usable()
                if (slot := pick(self._claimed)) is not None:
                    break
                self._condition.wait()
            self._claimed.add(slot)
        try:
            yield slot
        finally:
            with self._condition:
                self._claimed.discard(slot)
                # All of them: some wait for this slot, others for whichever is free.
                self._condition.notify_all()

    def close(self) -> None:
        """Close the document: every thread waiting for a slot, and every one that has a slot but has yet to read
        through it, raises ValueError. Returns once no call has a slot.

        In a process forked after the document was opened, it only marks the document closed: a slot claimed at the
        fork was claimed by a thread of the parent's, which never lets it go here, and the parent may have held the
        lock."""
        if os.getpid() != self._owner_pid:
            self._closed = True
            return
        with self._condition:
            self._closed = True
            self._condition.notify_all()
            while self._claimed:
                self._condition.wait()


class Slot:
    """A place for one of a document's workers, of which it has up to `max_workers`: one worker process after
    another fills it, each replacing the last when it is lost. It holds the present worker and the objects the
    caller holds from it. A call claims it through `claims`, the document's account, while the call runs."""

    def __init__(self, source: str | bytes, password: str | None, limits: Limits, claims: Claims) -> None:
        self.source = source  # the file's absolute path, or the document itself
        self.password = password
        self.limits = limits
        recycle = limits.recycle_mib
        self._recycle_bytes = (limits.memory_mib // 2 if recycle is None else recycle) * _MIB
        self._keep_bytes = self._recycle_bytes  # the most the present worker may hold and be kept
        self._recycled = False  # whether the present worker replaced one that held more than recycle_mib
        self._first_call_ended = False  # whether the present worker has answered a call, and been looked at since
        self._swept = False  # whether the garbage collector has been run for the present worker's proxies
        self._held_for = 0  # the proxies the present worker was last kept for, past its keep limit
        # The most bytes a reply may be: to a call on pypdfium2's API, the result limit; to one on pdfguard's own
        # reader, enough for a page's text, which is bounded by its own limit at 4 bytes a character at most.
        self._pdf_reply_limit = limits.max_result_mib * _MIB
        self._reader_reply_limit = 4 * limits.max_text_chars + _MIB
        self._claims = claims
        self._resources = _Resources()
        self._finalizer = weakref.finalize(self, self._resources.close)
        self.generation = 0  # which worker is the present one: it changes whenever a worker is retired
        self._live_proxies = 0
        # (generation, handle) of each Proxy collected since the last call
        self._collected: deque[tuple[int, int]] = deque()
        self._dropped: list[int] = []  # handles the present worker has yet to be told are dropped

    def end_worker(self) -> None:
        """End the present worker. Only once `Claims.close` has returned: a call still running on the slot would
        lose its worker."""
        self._resources.close()

    def _claim(self) -> AbstractContextManager["Slot"]:
        """Claim this slot, once no other call has it."""
        return self._claims.claim(lambda claimed: None if self in claimed else self)

    @property
    def worker_pid(self) -> int | None:
        """The process ID of the present worker, or None between workers."""
        worker = self._resources.worker
        return None if worker is None else worker.process.pid

    @contextmanager
    def reading(self, index: int) -> Generator[Callable[..., Any]]:
        """`read(method, *arguments)`, which calls a method of pdfguard's own reader in the worker for the page at
        `index`, for a caller that has claimed the slot, as `Document` does.
        Every request through it is made within one time limit and in one worker, and no other request on the
        slot comes between them. A `PdfError` from the call carries `index`, even one from opening the document
        in a new worker for it."""
        try:
            worker = self._ready_worker(self._deadline())
            deadline = self._deadline()  # the call's own: a new worker, and its opening the document, had theirs
            yield lambda method, *arguments: self._read(worker, deadline, method, *arguments)
        except PdfError as error:
            error.index = index
            raise

    def ask(self, op: str, *arguments: Any) -> Any:
        """What the worker answers to a request on its objects: what a `Proxy` asks."""
        with self._claim():
            # The worker first: one that died since the last call is replaced, and the request then names objects
            # of a worker that is gone, which raises Stale.
            worker = self._ready_worker(self._deadline())
            return self._request(worker, self._deadline(), (op, *arguments), self._pdf_reply_limit)

    def proxy(self, handle: int, type_name: str) -> Proxy:
        """A `Proxy` for an object the present worker has kept for the caller."""
        proxy = Proxy(_Location(self, handle, self.generation, type_name))
        # The finalizer may run at any moment, in any thread: it only leaves a note for the next call.
        weakref.finalize(proxy, self._collected.append, (self.generation, handle))
        self._live_proxies += 1
        return proxy

    def fixed_proxy(self, handle: int, type_name: str) -> Proxy:
        """A `Proxy` for an object that every worker keeps under the fixed handle `handle`, of the type named
        `type_name`."""
        return Proxy(_Location(self, handle, None, type_name))

    def _deadline(self) -> float:
        return time.monotonic() + self.limits.timeout_s

    def _read(self, worker: WorkerProcess, deadline: float, method: str, *arguments: Any) -> Any:
        """What pdfguard's own reader in `worker` gives."""
        reader = self.fixed_proxy(READER, "pdfguard._worker._Reader")
        return self._request(worker, deadline, ("call", reader, method, arguments, {}), self._reader_reply_limit)

    def _ready_worker(self, deadline: float) -> WorkerProcess:
        """A worker with this document open: the one from the last call, or a
        new one if that was lost, has died since, or holds too much to keep."""
        self._claims.check_usable()  # a call that claimed the slot before the document was closed reads no further
        self._count_collected()
        worker = self._resources.worker
        if worker is not None and self._keeps(worker):
            return worker
        recycled = worker is not None and worker.process.poll() is None  # alive, so it held too much
        self._retire()
        self._recycled = recycled
        worker = self._resources.worker = take_worker()
        try:
            # A document given as bytes goes apart from the request, and the worker opens what it receives: the
            # document is never copied, here or there.
            source = pickle.PickleBuffer(self.source) if isinstance(self.source, bytes) else self.source
            self._read(worker, deadline, "open", source, self.password)
        except BaseException:
            # A worker without the document open can answer nothing else.
            self._retire()
            raise
        return worker

    def _count_collected(self) -> None:
        """Count out the present worker's proxies collected since the last call, and have it told to drop their
        objects."""
        while self._collected:
            generation, handle = self._collected.popleft()
            if generation == self.generation:
                self._live_proxies -= 1
                self._dropped.append(handle)

    def _keeps(self, worker: WorkerProcess) -> bool:
        """Whether the present worker serves the next call: it has not exited, and holds no more than its keep
        limit. Past that, it is kept while the caller holds objects of its, up to halfway to the memory limit."""
        if worker.process.poll() is not None:
            return False
        if not self._first_call_ended:
            self._first_call_ended = True
            if self._recycled and worker.footprint > self._recycle_bytes:
                # Replacing it again would not help: the next worker would need as much for the same pages. Keep it
                # until it holds halfway from there to the memory limit, as the default recycle limit is halfway
                # from nothing.
                self._keep_bytes = (worker.footprint + self.limits.memory_mib * _MIB) // 2
        self._held_for = 0
        if worker.footprint <= self._keep_bytes:
            return True
        if self._live_proxies and not self._swept:
            # A Proxy the caller has let go of may still be in a reference cycle, which only the garbage collector
            # frees. Run it once for this worker, so that only Proxies still held keep it.
            self._swept = True
            gc.collect()
            self._count_collected()
        ceiling = (self._keep_bytes + self.limits.memory_mib * _MIB) // 2
        if self._live_proxies and worker.footprint <= ceiling:
            self._held_for = self._live_proxies
            return True
        return False

    def _retire(self) -> None:
        """End the present worker, if it has not ended, and with it every object the caller holds from it. A slot
        between workers has none to end."""
        worker = self._resources.worker
        if worker is None:
            return
        worker.kill()
        self._resources.worker = None
        self.generation += 1
        self._live_proxies = 0
        self._dropped.clear()
        self._keep_bytes = self._recycle_bytes
        self._recycled = False
        self._first_call_ended = False
        self._swept = False
        self._held_for = 0

    def _request(self, worker: WorkerProcess, deadline: float, request: tuple[Any, ...], reply_limit: int) -> Any:
        """What the worker answers to `request`, in at most `reply_limit` bytes: a longer answer raises
        `ResultTooLarge`."""
        buffer = io.BytesIO()
        pickler = _RequestPickler(buffer, self)
        pickler.dump(request)  # raises Stale for an object of a worker that is gone
        # The worker reads the header first and apart: the reply limit, the handles the caller has dropped, and the
        # size of each buffer that follows the request, in messages of at most CHUNK bytes.
        header = pickle.dumps((reply_limit, self._dropped, [len(each) for each in pickler.buffers]))
        self._dropped = []
        chunks = (each[start : start + CHUNK] for each in pickler.buffers for start in range(0, len(each), CHUNK))
        messages = [header + buffer.getbuffer(), *chunks]
        held = self._held_for
        try:
            # The read limit: past the reply limit, and a MiB for the error that says so, the worker is broken.
            reply = worker.request(messages, deadline, self.limits.memory_mib * _MIB, reply_limit + _MIB)
        except BaseException as error:
            self._retire()  # request() has ended it
            if isinstance(error, MemoryExceeded) and held:
                objects = "object" if held == 1 else "objects"
                kept = f"it had been kept past recycle_mib for {held} {objects} the caller holds from it"
                raise MemoryExceeded(f"{error}; {kept}") from None
            raise
        answer = _ReplyUnpickler(io.BytesIO(reply), self).load()
        if answer[0] == "ok":
            return answer[1]
        _, error, raised_at = answer
        if raised_at is not None:
            error.__cause__ = _WorkerTraceback(raised_at)
        # The error's traceback holds this frame, and the frame the request and its proxies: if the frame held the
        # error too, only the cyclic garbage collector, which may not run for the worker's whole life, would let go
        # of proxies the caller has dropped, and the worker would be kept for them.
        del answer
        try:
            raise error
        finally:
            del error
