"""A Windows Job Object around one `stile run --class` command: the accounting a cgroup scope gives on Linux.

The command's process is assigned to a job right after it starts; when it ends the job reports the CPU time (user plus
kernel), the peak memory of the job and the bytes read and written by every process that ran in it. Everything is read
through ctypes from kernel32, so nothing is installed. If a job cannot be made or assigned (an older Windows, a parent job
that forbids it) `Job.open()` returns None and the run goes ahead without accounting, recorded as unscoped.
"""
from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

JobObjectBasicAndIoAccountingInformation = 8
JobObjectExtendedLimitInformation = 9


class _IoCounters(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                                                  "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _BasicAccounting(ctypes.Structure):
    _fields_ = [("TotalUserTime", ctypes.c_longlong), ("TotalKernelTime", ctypes.c_longlong),
                ("ThisPeriodTotalUserTime", ctypes.c_longlong), ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]


class _BasicAndIo(ctypes.Structure):
    _fields_ = [("Basic", _BasicAccounting), ("Io", _IoCounters)]


class _BasicLimit(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _BasicLimit), ("IoInfo", _IoCounters), ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


def usage_from(basic: _BasicAndIo, ext: _ExtendedLimit) -> tuple[int, int, int, int]:
    """(cpu microseconds, peak bytes, read bytes, write bytes). Job times are in 100 ns units."""
    cpu = (basic.Basic.TotalUserTime + basic.Basic.TotalKernelTime) // 10
    return cpu, int(ext.PeakJobMemoryUsed), int(basic.Io.ReadTransferCount), int(basic.Io.WriteTransferCount)


class Job:
    def __init__(self, k32, handle) -> None:
        self._k32, self._h = k32, handle

    @classmethod
    def open(cls) -> "Job | None":
        """A new empty job, or None when this is not Windows or the job cannot be made."""
        if os.name != "nt":
            return None
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            h = k32.CreateJobObjectW(None, None)
            if not h:
                return None
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
                                                      ctypes.POINTER(wintypes.DWORD)]
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            return cls(k32, h)
        except (OSError, AttributeError):
            return None

    def assign(self, proc) -> bool:
        """Put a started process (a subprocess.Popen) in the job. Its children join it from here on."""
        try:
            return bool(self._k32.AssignProcessToJobObject(self._h, int(proc._handle)))  # noqa: SLF001 - Popen's own handle
        except (OSError, AttributeError, ValueError):
            return False

    def usage(self) -> tuple[int, int, int, int] | None:
        basic, ext, n = _BasicAndIo(), _ExtendedLimit(), wintypes.DWORD()
        ok1 = self._k32.QueryInformationJobObject(self._h, JobObjectBasicAndIoAccountingInformation, ctypes.byref(basic),
                                                  ctypes.sizeof(basic), ctypes.byref(n))
        ok2 = self._k32.QueryInformationJobObject(self._h, JobObjectExtendedLimitInformation, ctypes.byref(ext),
                                                  ctypes.sizeof(ext), ctypes.byref(n))
        return usage_from(basic, ext) if ok1 and ok2 else None

    def close(self) -> None:
        try:
            self._k32.CloseHandle(self._h)
        except OSError:
            pass
