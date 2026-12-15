"""Shared utilities for RiviZone performance benchmarks.

These helpers measure *this Python process* (RSS via psutil-free ctypes on
Windows) plus optional ffmpeg child-process memory, CPU utilization, and
total system RAM. Nothing here changes application behavior: it only reads
counters, samples processes, and writes JSON + Markdown.

Designed to run on the reference hardware (i3-1115G4, 2c/4t, Intel UHD +
Quick Sync) and on a RAM-constrained instance. Results are reproducible
because every benchmark uses fixed synthetic media samples it creates
itself inside its own temporary data folder.

Windows compatibility is mandatory: no psutil or other third-party
monitoring dependencies.
"""
from __future__ import annotations

import ctypes
import json
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

try:  # resource is Unix-only; Windows uses ctypes below
    import resource  # type: ignore
except Exception:  # pragma: no cover - Windows
    resource = None  # type: ignore

# --------------------------------------------------------------------------- process RSS / private bytes

def _win32_process_private_bytes(pid: Optional[int] = None) -> Optional[int]:
    """Best-effort per-process private bytes on Windows via GetProcessMemoryInfo.

    Returns None when unavailable. This is the process's own committed private
    memory (a close proxy for RSS), not total system RAM.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t),
            ]

        psapi = ctypes.WinDLL("psapi.dll")
        kernel32 = ctypes.windll.kernel32
        PROCESS_QUERY_INFORMATION = 0x0400
        PROCESS_VM_READ = 0x0010
        if pid is None:
            pid = kernel32.GetCurrentProcessId()
        h = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if not h:
            return None
        try:
            counters = PROCESS_MEMORY_COUNTERS_EX()
            counters.cb = ctypes.sizeof(counters)
            if psapi.GetProcessMemoryInfo(h, ctypes.byref(counters), ctypes.sizeof(counters)):
                return int(counters.PrivateUsage)
        finally:
            kernel32.CloseHandle(h)
    except Exception:  # pragma: no cover - best effort
        pass
    return None


def process_rss_bytes(pid: Optional[int] = None) -> int:
    """Resident/private set size of a process, in bytes.

    This is the process's own memory, *not* total system RAM.
    - Windows: GetProcessMemoryInfo PrivateUsage, bytes.
    - Linux: /proc/[pid]/status VmHWM (peak high-water mark), kilobytes.
    - macOS / Unix fallback: resource.ru_maxrss, kilobytes.
    """
    if sys.platform == "win32":
        val = _win32_process_private_bytes(pid)
        if val is not None:
            return val
    target = pid or os.getpid()
    try:
        with open(f"/proc/{target}/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    if resource is not None:
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    return 0


def process_rss_mb(pid: Optional[int] = None) -> float:
    return process_rss_bytes(pid) / (1024 * 1024)


# --------------------------------------------------------------------------- continuous memory sampling

class MemorySampler:
    """Continuously samples process RSS and ffmpeg child memory on a background
    thread so that peak values during a benchmark are captured, not just
    start/end snapshots.

    Short-lived child processes (ffmpeg encodes) may start and finish between
    two end-point samples, so continuous sampling at ~100ms captures their
    peak.
    """

    def __init__(self, interval: float = 0.1):
        self.interval = interval
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.peak_rss_mb: Optional[float] = None
        self.peak_ffmpeg_mb: Optional[float] = None
        self.peak_tree_mb: Optional[float] = None
        self.min_ram_available_mb: Optional[float] = None
        self._max_ram_available_bytes: Optional[int] = None

    def _sample_once(self) -> None:
        rss = process_rss_mb()
        ff = ffmpeg_process_tree_mb()
        tree = rss + (ff or 0.0)
        if self.peak_rss_mb is None or rss > self.peak_rss_mb:
            self.peak_rss_mb = rss
        if ff is not None and (self.peak_ffmpeg_mb is None or ff > self.peak_ffmpeg_mb):
            self.peak_ffmpeg_mb = ff
        if self.peak_tree_mb is None or tree > self.peak_tree_mb:
            self.peak_tree_mb = tree
        ram = system_ram_bytes()
        if ram and "ram_available_bytes" in ram:
            avail = ram["ram_available_bytes"]
            if self._max_ram_available_bytes is None or avail > self._max_ram_available_bytes:
                self._max_ram_available_bytes = avail
            # min available = total - max observed usage; track min available directly
            if self.min_ram_available_mb is None:
                self.min_ram_available_mb = avail / (1024 * 1024)
            else:
                self.min_ram_available_mb = min(
                    self.min_ram_available_mb, avail / (1024 * 1024)
                )

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._sample_once()
            except Exception:
                pass
            self._stop.wait(self.interval)

    def start(self) -> None:
        self._stop.clear()
        self.peak_rss_mb = None
        self.peak_ffmpeg_mb = None
        self.peak_tree_mb = None
        self.min_ram_available_mb = None
        self._max_ram_available_bytes = None
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> dict:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        # Final sample
        try:
            self._sample_once()
        except Exception:
            pass
        return {
            "peak_rss_mb": round(self.peak_rss_mb, 2) if self.peak_rss_mb is not None else None,
            "peak_ffmpeg_mb": round(self.peak_ffmpeg_mb, 2) if self.peak_ffmpeg_mb is not None else None,
            "peak_tree_mb": round(self.peak_tree_mb, 2) if self.peak_tree_mb is not None else None,
            "min_ram_available_mb": round(self.min_ram_available_mb, 2) if self.min_ram_available_mb is not None else None,
        }


# --------------------------------------------------------------------------- process tree memory (ffmpeg children)

def _win32_ffmpeg_private_bytes() -> Optional[int]:
    """Sum of PrivateUsage for all ffmpeg.exe processes on Windows.

    Uses tasklist (no psutil dependency). Returns None on failure.
    """
    if sys.platform != "win32":
        return None
    try:
        out = subprocess.run(
            ["tasklist", "/fi", "imagename eq ffmpeg.exe", "/fo", "csv"],
            capture_output=True, text=True, timeout=10,
        )
        if out.returncode != 0:
            return None
        lines = [l for l in out.stdout.splitlines() if "ffmpeg.exe" in l.lower()]
        total = 0
        for line in lines:
            parts = [p.strip().strip('"') for p in line.split(",")]
            if len(parts) >= 5:
                mem_str = parts[4].replace(",", "").replace(" K", "")
                try:
                    total += int(mem_str) * 1024  # tasklist reports KB
                except ValueError:
                    pass
        return total if total > 0 else None
    except Exception:  # pragma: no cover - best effort
        pass
    return None


def ffmpeg_process_tree_mb() -> Optional[float]:
    """Total memory (MB) of ffmpeg child processes, or None if unavailable."""
    val = _win32_ffmpeg_private_bytes()
    if val is not None:
        return val / (1024 * 1024)
    return None


# --------------------------------------------------------------------------- system RAM

def system_ram_bytes() -> Optional[Dict[str, int]]:
    """Total and available physical RAM (system-wide), distinct from process RSS."""
    if sys.platform == "win32":
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullExtendedVirtual", ctypes.c_ulonglong),
                ]
            m = MEMORYSTATUSEX()
            m.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                return {
                    "ram_total_bytes": int(m.ullTotalPhys),
                    "ram_available_bytes": int(m.ullAvailPhys),
                }
        except Exception:  # pragma: no cover - best effort
            pass
        return None
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            info: Dict[str, int] = {}
            for line in f:
                if line.startswith("MemTotal:"):
                    info["ram_total_bytes"] = int(line.split()[1]) * 1024
                elif line.startswith("MemAvailable:"):
                    info["ram_available_bytes"] = int(line.split()[1]) * 1024
            if info:
                return info
    except OSError:
        pass
    return None


# --------------------------------------------------------------------------- CPU utilization

class CPUSampler:
    """Sample CPU time to compute utilization %.

    Windows: uses GetProcessTimes via ctypes. FILETIME values are in 100-nanosecond
    intervals; they are converted to seconds before computing utilization.

    Linux: reads /proc/stat and /proc/self/stat.

    Returns process CPU percent (0-100, relative to one logical core) and system
    CPU percent separately. Returns None for either value when a measurement
    genuinely cannot be obtained (e.g., first call primes the sampler, or the
    OS API fails).
    """

    def __init__(self):
        self._last_proc: Optional[tuple] = None
        self._last_sys: Optional[tuple] = None
        self._last_wall: Optional[float] = None

    def _sample(self) -> Optional[tuple]:
        """Return (proc_user_seconds, proc_kernel_seconds, sys_busy, sys_total, wall)."""
        wall = time.perf_counter()
        if sys.platform == "win32":
            try:
                import ctypes
                from ctypes import wintypes

                class FILETIME(ctypes.Structure):
                    _fields_ = [("dwLowDateTime", ctypes.c_ulong),
                                ("dwHighDateTime", ctypes.c_ulong)]

                kernel32 = ctypes.windll.kernel32
                # Open the current process with limited query rights.
                # GetCurrentProcess() returns a pseudo-handle that GetProcessTimes
                # rejects; OpenProcess + PROCESS_QUERY_LIMITED_INFORMATION works.
                pid = kernel32.GetCurrentProcessId()
                PROCESS_QUERY_LIMITED_INFORMATION = 0x00001000
                h = kernel32.OpenProcess(
                    PROCESS_QUERY_LIMITED_INFORMATION, False, pid
                )
                if not h:
                    return None
                try:
                    creation = FILETIME(); exit_ = FILETIME()
                    kernel = FILETIME(); user = FILETIME()
                    if kernel32.GetProcessTimes(h, ctypes.byref(creation),
                                                ctypes.byref(exit_),
                                                ctypes.byref(kernel),
                                                ctypes.byref(user)) == 0:
                        return None
                    # FILETIME is 100-nanosecond intervals; convert to seconds
                    proc_user = ((user.dwHighDateTime << 32) | user.dwLowDateTime) / 1e7
                    proc_kernel = ((kernel.dwHighDateTime << 32) | kernel.dwLowDateTime) / 1e7
                    # System times not available per-process without
                    # NtQuerySystemInformation; report None for system CPU on Windows.
                    return (proc_user, proc_kernel, None, None, wall)
                finally:
                    kernel32.CloseHandle(h)
            except Exception:  # pragma: no cover - best effort
                return None
        else:
            try:
                with open("/proc/stat", "r", encoding="ascii") as f:
                    line = f.readline()
                parts = [int(x) for x in line.split()[1:]]
                sys_busy = sum(parts[:3]) + sum(parts[5:])
                sys_total = sum(parts)
                with open(f"/proc/{os.getpid()}/stat", "r", encoding="ascii") as f:
                    fields = f.read().split()
                clk_tck = os.sysconf("SC_CLK_TCK")
                proc_user = int(fields[13]) / clk_tck
                proc_kernel = int(fields[14]) / clk_tck
                return (proc_user, proc_kernel, float(sys_busy) / clk_tck,
                        float(sys_total) / clk_tck, wall)
            except Exception:  # pragma: no cover - best effort
                return None

    def utilization(self) -> tuple[Optional[float], Optional[float]]:
        """Return (process_cpu_percent, system_cpu_percent) since the last call.

        Process CPU is relative to one logical core (0-100%). System CPU is the
        overall system utilization (0-100%, Linux only; None on Windows).

        Returns (None, None) on first call (primes the sampler) or when a
        measurement genuinely cannot be obtained.
        """
        sample = self._sample()
        if sample is None:
            return (None, None)
        if sys.platform == "win32":
            proc_user, proc_kernel, _, _, wall = sample
            if self._last_proc is None:
                self._last_proc = (proc_user, proc_kernel)
                self._last_wall = wall
                return (None, None)
            last_user, last_kernel = self._last_proc
            last_wall = self._last_wall
            proc_delta = (proc_user - last_user) + (proc_kernel - last_kernel)
            wall_delta = wall - last_wall
            self._last_proc = (proc_user, proc_kernel)
            self._last_wall = wall
            if wall_delta <= 0:
                return (None, None)
            # Process CPU relative to one logical core: a fully-loaded single core
            # reports 100%, regardless of how many cores the machine has.
            val = 100.0 * proc_delta / wall_delta
            return (max(0.0, min(100.0, val)), None)
        else:
            proc_user, proc_kernel, sys_busy, sys_total, wall = sample
            if self._last_proc is None:
                self._last_proc = (proc_user, proc_kernel)
                self._last_sys = (sys_busy, sys_total)
                self._last_wall = wall
                return (None, None)
            last_user, last_kernel = self._last_proc
            last_sys_busy, last_sys_total = self._last_sys
            last_wall = self._last_wall
            proc_delta = (proc_user - last_user) + (proc_kernel - last_kernel)
            sys_delta = sys_total - last_sys_total
            self._last_proc = (proc_user, proc_kernel)
            self._last_sys = (sys_busy, sys_total)
            self._last_wall = wall
            if sys_delta <= 0:
                return (None, None)
            proc_val = 100.0 * proc_delta / sys_delta
            sys_val = 100.0 * sys_delta / sys_delta
            return (max(0.0, min(100.0, proc_val)),
                    max(0.0, min(100.0, sys_val)))


class Timer:
    """Context manager that records wall time, process RSS, CPU utilization,
    and ffmpeg child memory around a block. Also starts a MemorySampler for
    continuous peak tracking."""

    def __init__(self, label: str = "", sample_cpu: bool = True,
                 sample_memory: bool = True):
        self.label = label
        self.wall_seconds: Optional[float] = None
        self.rss_start_mb: Optional[float] = None
        self.rss_peak_mb: Optional[float] = None
        # process_cpu_percent: CPU usage during the timed block, relative to one
        # logical core (0-100%). system_cpu_percent: overall system CPU (Linux
        # only; None on Windows).
        self.process_cpu_percent: Optional[float] = None
        self.system_cpu_percent: Optional[float] = None
        self.ffmpeg_start_mb: Optional[float] = None
        self.ffmpeg_end_mb: Optional[float] = None
        self.memory_sample: Optional[dict] = None
        self._sampler = CPUSampler() if sample_cpu else None
        self._mem_sampler = MemorySampler() if sample_memory else None

    def __enter__(self):
        self.rss_start_mb = process_rss_mb()
        self.ffmpeg_start_mb = ffmpeg_process_tree_mb()
        if self._sampler:
            self._sampler.utilization()  # prime the sampler (returns (None, None))
        if self._mem_sampler:
            self._mem_sampler.start()
        self._t0 = time.perf_counter()
        return self

    def __exit__(self, *exc):
        self.wall_seconds = time.perf_counter() - self._t0
        self.rss_peak_mb = process_rss_mb()
        self.ffmpeg_end_mb = ffmpeg_process_tree_mb()
        if self._sampler:
            # The first utilization() call after priming measures CPU usage
            # during the timed block (between the prime in __enter__ and this
            # call). A second call immediately after would measure ~0% since no
            # work happened between the two calls, so we only use the first.
            proc_cpu, sys_cpu = self._sampler.utilization()
            self.process_cpu_percent = proc_cpu
            self.system_cpu_percent = sys_cpu
        if self._mem_sampler:
            self.memory_sample = self._mem_sampler.stop()
        return False


def wall_now() -> float:
    return time.perf_counter()


# --------------------------------------------------------------------------- hardware & config capture

def capture_hardware() -> Dict[str, Any]:
    """Record the machine the benchmark runs on, so results are never compared
    across different hardware by mistake."""
    info: Dict[str, Any] = {
        "platform": platform.platform(),
        "system": platform.system(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
    }
    ram = system_ram_bytes()
    if ram:
        info.update(ram)
    return info


def capture_config() -> Dict[str, Any]:
    """Snapshot the active PeakCut configuration relevant to performance.

    Reads from studio/config without starting the server, so nothing of the
    application runs.
    """
    from studio import config  # imported late so PYTHONPATH is set by caller

    return {
        "PEAKCUT_DATA": str(config.DATA_DIR),
        "PEAKCUT_PORT": config.PORT,
        "PEAKCUT_ASR_MODEL": config.ASR_MODEL_NAME,
        "PEAKCUT_ASR_MODEL_AR": config.ASR_MODEL_AR,
        "JOB_WORKERS": config.JOB_WORKERS,
        "LIVE_RENDER_WORKERS": config.LIVE_RENDER_WORKERS,
        "MAX_ACTIVE_JOBS_PER_USER": config.MAX_ACTIVE_JOBS_PER_USER,
        "MAX_LIVE_TOTAL": config.MAX_LIVE_TOTAL,
        "OUT_W": config.OUT_W,
        "OUT_H": config.OUT_H,
        "OUT_FPS": config.OUT_FPS,
        "MAX_SOURCE_HEIGHT": config.MAX_SOURCE_HEIGHT,
        "KEEP_SOURCE": config.KEEP_SOURCE,
        "TIDY": config.TIDY,
        "SKIP_STATIC": config.SKIP_STATIC,
        "AI_PROVIDER": config.AI_PROVIDER,
        "MIN_FREE_RAM_GB": getattr(config, "MIN_FREE_RAM_GB", None),
        "BUSY_CPU": getattr(config, "BUSY_CPU", None),
    }


def capture_ffmpeg() -> Dict[str, Any]:
    """Probe ffmpeg capabilities relevant to rendering (codecs, filters, hwaccel)."""
    import shutil

    ffmpeg = shutil.which("ffmpeg")
    out: Dict[str, Any] = {"ffmpeg_path": ffmpeg, "version": None,
                           "has_libass": False, "has_libx264": False,
                           "has_h264_qsv": False, "has_nvenc": False}
    if not ffmpeg:
        return out
    try:
        v = subprocess.run([ffmpeg, "-version"], capture_output=True, text=True,
                           check=True, timeout=30).stdout
        out["version"] = v.splitlines()[0] if v else None
    except Exception:
        pass
    try:
        filters = subprocess.run([ffmpeg, "-hide_banner", "-filters"],
                                 capture_output=True, text=True, check=True,
                                 timeout=30).stdout
        out["has_libass"] = "ass" in filters
        encoders = subprocess.run([ffmpeg, "-hide_banner", "-encoders"],
                                  capture_output=True, text=True, check=True,
                                  timeout=30).stdout
        out["has_libx264"] = "libx264" in encoders
        out["has_h264_qsv"] = "h264_qsv" in encoders
        out["has_nvenc"] = "nvenc" in encoders
    except Exception:
        pass
    return out


# --------------------------------------------------------------------------- fixed synthetic media

def make_test_video(path: Path, duration_s: float = 10.0,
                    size: str = "640x360", rate: int = 15) -> Path:
    """Create a fixed synthetic test video with audio using ffmpeg lavfi.

    Deterministic (same inputs every run) so benchmark comparisons are fair.
    Returns the path to the created MP4.
    """
    import shutil
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required to create test media")
    subprocess.run(
        [ffmpeg, "-y", "-v", "error",
         "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}:d={duration_s}",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
         "-shortest", "-c:v", "libx264", "-preset", "ultrafast",
         "-pix_fmt", "yuv420p", "-c:a", "aac",
         "-t", str(duration_s), str(path)],
        check=True, capture_output=True,
    )
    return path


def make_test_audio(path: Path, duration_s: float = 30.0,
                    sample_rate: int = 16000) -> Path:
    """Create a fixed synthetic 16 kHz mono WAV for transcription benchmarks.

    This is a pure sine tone, NOT speech. It does not produce recognizable words
    from the speech recognizer. Use only for measuring decode overhead, not
    transcription accuracy.
    """
    import numpy as np
    import soundfile as sf
    t = np.arange(int(duration_s * sample_rate)) / sample_rate
    audio = 0.3 * np.sin(2 * np.pi * 440 * t)
    sf.write(str(path), audio.astype(np.float32), sample_rate)
    return path


# --------------------------------------------------------------------------- structured results

class BenchmarkResult:
    """One benchmark measurement: hardware, config, timings, RSS, pass/fail."""

    def __init__(self, name: str):
        self.name = name
        self.started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.hardware: Dict[str, Any] = {}
        self.config: Dict[str, Any] = {}
        self.ffmpeg: Dict[str, Any] = {}
        self.metrics: Dict[str, Any] = {}
        self.notes: List[str] = []
        self.passed: bool = True
        self.failure: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "started_at": self.started_at,
            "hardware": self.hardware,
            "config": self.config,
            "ffmpeg": self.ffmpeg,
            "metrics": self.metrics,
            "notes": self.notes,
            "passed": self.passed,
            "failure": self.failure,
        }


def save_json(results: List[BenchmarkResult], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump([r.to_dict() for r in results], f, indent=2)


def save_markdown(results: List[BenchmarkResult], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# RiviZone Performance Baseline",
             "",
             f"Generated: {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}",
             "",
             "## Summary",
             ""]
    for r in results:
        status = "PASS" if r.passed else "FAIL"
        lines.append(f"- **{r.name}**: {status}")
        if r.failure:
            lines.append(f"  - failure: {r.failure}")
    lines.append("")
    lines.append("## Details")
    for r in results:
        lines.append(f"### {r.name}")
        lines.append(f"- Started: {r.started_at}")
        lines.append(f"- Passed: {r.passed}")
        if r.failure:
            lines.append(f"- Failure: {r.failure}")
        if r.hardware:
            lines.append("- Hardware:")
            for k, v in r.hardware.items():
                lines.append(f"  - {k}: {v}")
        if r.config:
            lines.append("- Config:")
            for k, v in r.config.items():
                lines.append(f"  - {k}: {v}")
        if r.ffmpeg:
            lines.append("- ffmpeg:")
            for k, v in r.ffmpeg.items():
                lines.append(f"  - {k}: {v}")
        if r.metrics:
            lines.append("- Metrics:")
            for k, v in r.metrics.items():
                lines.append(f"  - {k}: {v}")
        if r.notes:
            lines.append("- Notes:")
            for n in r.notes:
                lines.append(f"  - {n}")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
