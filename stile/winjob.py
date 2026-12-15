"""A Windows Job Object around one `stile run --class` command: the accounting a cgroup scope gives on Linux.

The command's process is started suspended, assigned to a job, then resumed (so no grandchild escapes); when it ends the job reports the CPU time (user plus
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
JOB_OBJECT_LIMIT_PRIORITY_CLASS = 0x20
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x200
CREATE_SUSPENDED = 0x4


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


def in_named_job(name: str) -> bool | None:
    """Is this process in the job called `name`? None when there is no such job (or not Windows): the caller has no evidence."""
    if os.name != "nt":
        return None
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenJobObjectW.restype = wintypes.HANDLE
        k32.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenJobObjectW(0x4, False, name)  # JOB_OBJECT_QUERY
        if not h:
            return None
        try:
            r = wintypes.BOOL()
            return bool(r.value) if k32.IsProcessInJob(k32.GetCurrentProcess(), h, ctypes.byref(r)) else None
        finally:
            k32.CloseHandle(h)
    except (OSError, AttributeError):
        return None


class Job:
    def __init__(self, k32, handle) -> None:
        self._k32, self._h = k32, handle
        self.limits_ok = True  # False when a requested class or memory cap could not be set

    @classmethod
    def open(cls, priority: int | None = None, memory_max: int | None = None, name: str | None = None) -> "Job | None":
        """A new empty job (named `name` when given, so a nested run can find it), or None when this is not Windows or the job cannot be made. With `priority` (a process priority
        class flag) every process in the job gets that class, so a grandchild keeps what the direct child was given (Windows
        passes on only IDLE and BELOW_NORMAL by itself). With `memory_max` (bytes) the job's total committed memory is capped:
        an allocation past it fails in the process that makes it."""
        if os.name != "nt":
            return None
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            h = k32.CreateJobObjectW(None, name)
            if not h:
                return None
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
                                                      ctypes.POINTER(wintypes.DWORD)]
            k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            job = cls(k32, h)
            if priority is not None or memory_max is not None:
                job.limits_ok = job._set_limits(priority, memory_max)  # noqa: SLF001 - a failure only leaves the class to the direct child
            return job
        except (OSError, AttributeError):
            return None

    def _set_limits(self, priority: int | None, memory_max: int | None) -> bool:
        ext = _ExtendedLimit()  # no kill-on-close flag: the command outlives the handle
        if priority is not None:
            ext.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_PRIORITY_CLASS
            ext.BasicLimitInformation.PriorityClass = priority
        if memory_max is not None:
            ext.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_JOB_MEMORY
            ext.JobMemoryLimit = memory_max
        return bool(self._k32.SetInformationJobObject(self._h, JobObjectExtendedLimitInformation, ctypes.byref(ext),
                                                      ctypes.sizeof(ext)))

    def resume(self, proc) -> bool:
        """Let a process started with CREATE_SUSPENDED run (after `assign`, so nothing it starts is outside the job).
        False when it could not be resumed (NtResumeProcess returns a non-zero NTSTATUS on failure)."""
        try:
            ntdll = ctypes.WinDLL("ntdll")
            ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
            ntdll.NtResumeProcess.restype = ctypes.c_long
            return ntdll.NtResumeProcess(int(proc._handle)) >= 0  # noqa: SLF001 - Popen's own handle
        except (OSError, AttributeError, ValueError):
            return False

    def terminate(self) -> bool:
        """End every process in the job (the direct child and its grandchildren)."""
        try:
            self._k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            return bool(self._k32.TerminateJobObject(self._h, 1))
        except (OSError, AttributeError):
            return False

    def total_processes(self) -> int | None:
        """Processes that have ever been in the job (the direct child and everything it started)."""
        basic, n = _BasicAndIo(), wintypes.DWORD()
        if not self._k32.QueryInformationJobObject(self._h, JobObjectBasicAndIoAccountingInformation, ctypes.byref(basic),
                                                   ctypes.sizeof(basic), ctypes.byref(n)):
            return None
        return int(basic.Basic.TotalProcesses)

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
