"""The operating system's own hold on a worker's memory, where it offers one that needs no privileges: on
Windows, a job object that refuses the worker any memory committed past the limit, and ends the worker when the
calling process ends, however it ends. Elsewhere there is none, and the sampled footprint is the only limit.
"""

import sys

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    _kernel32.CreateIoCompletionPort.restype = wintypes.HANDLE
    _kernel32.CreateIoCompletionPort.argtypes = (wintypes.HANDLE, wintypes.HANDLE, ctypes.c_size_t, wintypes.DWORD)
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _kernel32.GetQueuedCompletionStatus.restype = wintypes.BOOL
    _kernel32.GetQueuedCompletionStatus.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.DWORD,
    )
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)

    _ASSOCIATE_COMPLETION_PORT = 7  # JobObjectAssociateCompletionPortInformation
    _EXTENDED_LIMITS = 9  # JobObjectExtendedLimitInformation
    _LIMIT_PROCESS_MEMORY = 0x100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
    _LIMIT_KILL_ON_JOB_CLOSE = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    _MESSAGE_PROCESS_MEMORY_LIMIT = 9  # JOB_OBJECT_MSG_PROCESS_MEMORY_LIMIT
    _PROCESS_SET_QUOTA_AND_TERMINATE = 0x0100 | 0x0001  # what assigning a process to a job needs of its handle
    _INVALID_HANDLE = wintypes.HANDLE(-1)

    class _BasicLimits(ctypes.Structure):  # JOBOBJECT_BASIC_LIMIT_INFORMATION
        _fields_ = (
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        )

    class _ExtendedLimits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = (
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        )

    class _CompletionPort(ctypes.Structure):  # JOBOBJECT_ASSOCIATE_COMPLETION_PORT
        _fields_ = (("CompletionKey", ctypes.c_void_p), ("CompletionPort", wintypes.HANDLE))

    def _checked(result: int | None) -> int:
        if not result or result == _INVALID_HANDLE.value:
            raise ctypes.WinError(ctypes.get_last_error())
        return result

    class MemoryCap:
        """A job object holding one worker process. Past its limit, the worker's
        allocations fail, and the job posts a message to a completion port, which
        is how the calling process learns of it whatever the worker made of the
        failure: a crash, a MemoryError, or a page drawn without what it lacked.
        Windows does not guarantee that the message arrives: the limit holds
        either way, but a refusal the worker lived through can go unseen.

        The job ends the worker when its last handle closes, which this process
        holds: the worker cannot outlive it, even one too busy to see its
        standard input close."""

        def __init__(self, pid: int) -> None:
            self._limit = 0  # bytes, once set
            self._port: int | None = None
            self._job: int | None = _checked(_kernel32.CreateJobObjectW(None, None))
            try:
                self._port = _checked(_kernel32.CreateIoCompletionPort(_INVALID_HANDLE, None, 0, 1))
                port = _CompletionPort(None, self._port)
                _checked(
                    _kernel32.SetInformationJobObject(
                        self._job, _ASSOCIATE_COMPLETION_PORT, ctypes.byref(port), ctypes.sizeof(port)
                    )
                )
                self._set_limits(0)
                process = _checked(_kernel32.OpenProcess(_PROCESS_SET_QUOTA_AND_TERMINATE, False, pid))
                try:
                    _checked(_kernel32.AssignProcessToJobObject(self._job, process))
                finally:
                    _kernel32.CloseHandle(process)
            except BaseException:
                self.close()
                raise

        def limit(self, memory_bytes: int) -> None:
            """Refuse the worker any memory committed past `memory_bytes` from now on."""
            if memory_bytes == self._limit:
                return
            self._set_limits(memory_bytes)
            self._limit = memory_bytes

        def _set_limits(self, memory_bytes: int) -> None:
            """The job's limits: the worker ends with the job, and is refused memory past `memory_bytes`, unless 0."""
            limits = _ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = _LIMIT_KILL_ON_JOB_CLOSE | (
                _LIMIT_PROCESS_MEMORY if memory_bytes else 0
            )
            limits.ProcessMemoryLimit = memory_bytes
            _checked(
                _kernel32.SetInformationJobObject(
                    self._job, _EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)
                )
            )

        def has_refused(self) -> bool:
            """Whether the job has told of the worker being refused memory since the last time this was asked."""
            message, key, overlapped = wintypes.DWORD(), ctypes.c_size_t(), ctypes.c_void_p()
            refused = False
            # Every message waiting, without waiting for more: the job also tells of the worker starting and ending.
            while _kernel32.GetQueuedCompletionStatus(
                self._port, ctypes.byref(message), ctypes.byref(key), ctypes.byref(overlapped), 0
            ):
                refused |= message.value == _MESSAGE_PROCESS_MEMORY_LIMIT
            return refused

        def close(self) -> None:
            """Let go of the job and its port, which ends the worker if it has not ended; a second call does nothing."""
            for handle in (self._job, self._port):
                if handle is not None:
                    _kernel32.CloseHandle(handle)
            self._job = self._port = None

else:

    class MemoryCap:
        """None to be had: the calling process's sampling of the worker's footprint is the only limit."""

        def __init__(self, pid: int) -> None:
            pass

        def limit(self, memory_bytes: int) -> None:
            pass

        def has_refused(self) -> bool:
            return False

        def close(self) -> None:
            pass
