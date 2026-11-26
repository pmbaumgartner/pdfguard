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

    def footprint(pid: int) -> int:
        """Bytes charged to the process `pid`, resident or compressed; 0 once it has exited."""
        info = _RusageInfoV2()
        if _libproc.proc_pid_rusage(pid, _RUSAGE_INFO_V2, ctypes.byref(info)) != 0:
            return 0
        return info.ri_phys_footprint

elif sys.platform == "win32":
    import psutil

    def footprint(pid: int) -> int:
        """Bytes committed to the process `pid`, in memory or paged out; 0 once it
        is gone, which on Windows can be a moment after it has exited."""
        try:
            return psutil.Process(pid).memory_info().vms
        except psutil.Error:
            return 0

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
