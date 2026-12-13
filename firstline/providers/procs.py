"""Agent processes never outlive their session, or the engine.

A coding agent CLI starts processes of its own (a shell per command, MCP servers,
subagents, and behind an npm ``.cmd`` wrapper the CLI itself), so stopping only the process
the engine started leaves the rest running. Three things make sure nothing is left behind:

- stopping a session stops its whole process tree (``taskkill /T`` on Windows, the
  process group elsewhere);
- the engine keeps the sessions it runs, and stops them all when it shuts down
  (``stop_all``), so a restarted studio does not find the old ones still working;
- on Windows the engine puts itself in a job object that ends its processes when the engine
  ends, so even an engine that is killed or crashes takes its agents with it. The engine
  itself is in the job, not each session: a process started inside a job is in it from its
  first instant, before it can start anything of its own.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from typing import Any

_live: set[subprocess.Popen[Any]] = set()
_lock = threading.Lock()
_job: Any = None


def popen_options() -> dict[str, Any]:
    """Extra Popen arguments: elsewhere than Windows, a session leads its own process group."""
    return {} if os.name == "nt" else {"start_new_session": True}


def track(proc: subprocess.Popen[Any]) -> None:
    with _lock:
        _live.add(proc)


def contain() -> None:
    """Windows: from now on, everything this process starts ends when it ends. Idempotent."""
    if os.name == "nt":
        _enter_job()


def untrack(proc: subprocess.Popen[Any]) -> None:
    with _lock:
        _live.discard(proc)


def stop(proc: subprocess.Popen[Any], *, grace_s: float = 5.0) -> None:
    """Stop a session and everything it started."""
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=30, check=False)
        else:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                proc.terminate()
        try:
            proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            if os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            proc.kill()
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass


def stop_all() -> int:
    """Stop every session still running (the engine is shutting down). Returns how many."""
    with _lock:
        running = [p for p in _live if p.poll() is None]
    for p in running:
        stop(p, grace_s=2.0)
    return len(running)


def _enter_job() -> None:
    """Windows: put this process in a job that is closed, and its processes ended, with it."""
    global _job  # noqa: PLW0603
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.GetCurrentProcess.restype = wintypes.HANDLE  # a pseudo-handle (-1): passed as a HANDLE, not an int
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        with _lock:
            if _job is None:
                job = k32.CreateJobObjectW(None, None)
                if not job:
                    return

                class _Basic(ctypes.Structure):
                    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

                class _Io(ctypes.Structure):
                    _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                                                              "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

                class _Extended(ctypes.Structure):
                    _fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", _Io), ("ProcessMemoryLimit", ctypes.c_size_t),
                                ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                                ("PeakJobMemoryUsed", ctypes.c_size_t)]

                info = _Extended()
                info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):  # JobObjectExtendedLimitInformation
                    k32.CloseHandle(job)
                    return
                # Held open for the engine's lifetime; closed (and the job ended) when it exits.
                if not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
                    k32.CloseHandle(job)
                    return
                _job = job
    except Exception:  # noqa: BLE001 — without a job, stop()/stop_all() still apply
        pass
