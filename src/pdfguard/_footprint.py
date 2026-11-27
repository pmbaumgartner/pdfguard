"""The memory a process holds, as its operating system accounts it."""

import ctypes
import ctypes.util
import sys

if sys.platform == "darwin":
    _libproc = ctypes.CDLL(ctypes.util.find_library("proc"))

    class _RusageInfoV2(ctypes.Structure):
        _fields_ = (
            ("ri_uuid", ctypes.c_uint8 * 16),
            *(
                (name, ctypes.c_uint64)
                for name in (
                    "ri_user_time",
                    "ri_system_time",
                    "ri_pkg_idle_wkups",
                    "ri_interrupt_wkups",
                    "ri_pageins",
                    "ri_wired_size",
                    "ri_resident_size",
                    "ri_phys_footprint",
                    "ri_proc_start_abstime",
                    "ri_proc_exit_abstime",
                    "ri_child_user_time",
                    "ri_child_system_time",
                    "ri_child_pkg_idle_wkups",
                    "ri_child_interrupt_wkups",
                    "ri_child_pageins",
                    "ri_child_elapsed_abstime",
                    "ri_diskio_bytesread",
                    "ri_diskio_byteswritten",
                )
            ),
        )

    _RUSAGE_INFO_V2 = 2
    _libproc.proc_pid_rusage.restype = ctypes.c_int
    _libproc.proc_pid_rusage.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.POINTER(_RusageInfoV2))

    def footprint(pid: int) -> int:
        """Bytes charged to the process `pid`, resident or compressed; 0 once it has exited."""
        info = _RusageInfoV2()
        if _libproc.proc_pid_rusage(pid, _RUSAGE_INFO_V2, ctypes.byref(info)) != 0:
            return 0
        return info.ri_phys_footprint

elif sys.platform == "win32":
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _MemoryCounters(ctypes.Structure):  # PROCESS_MEMORY_COUNTERS_EX
        _fields_ = (
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            *(
                (name, ctypes.c_size_t)
                for name in (
                    "PeakWorkingSetSize",
                    "WorkingSetSize",
                    "QuotaPeakPagedPoolUsage",
                    "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage",
                    "QuotaNonPagedPoolUsage",
                    "PagefileUsage",
                    "PeakPagefileUsage",
                    "PrivateUsage",
                )
            ),
        )

    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    _kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
    _kernel32.K32GetProcessMemoryInfo.argtypes = (wintypes.HANDLE, ctypes.POINTER(_MemoryCounters), wintypes.DWORD)
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _STILL_ACTIVE = 259

    def footprint(pid: int) -> int:
        """Bytes committed to the process `pid`, in memory or paged out, as its job's
        memory limit counts them; 0 once it has exited."""
        process = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not process:
            return 0  # gone, and no handle to it is left
        try:
            # A process that has exited is still there while a handle to it is open, as the calling process's is.
            status = wintypes.DWORD()
            if not _kernel32.GetExitCodeProcess(process, ctypes.byref(status)) or status.value != _STILL_ACTIVE:
                return 0
            counters = _MemoryCounters(cb=ctypes.sizeof(_MemoryCounters))
            if not _kernel32.K32GetProcessMemoryInfo(process, ctypes.byref(counters), counters.cb):
                return 0
            return counters.PrivateUsage
        finally:
            _kernel32.CloseHandle(process)

else:

    def footprint(pid: int) -> int:
        """Bytes the process `pid` holds, resident or swapped out; 0 once it has exited."""
        try:
            with open(f"/proc/{pid}/status", "rb") as status:
                lines = status.read().splitlines()
        except OSError:
            return 0
        # A process that has exited but is not yet reaped has neither line.
        return sum(int(line.split()[1]) * 1024 for line in lines if line.startswith((b"VmRSS:", b"VmSwap:")))
