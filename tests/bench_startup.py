"""Measure application startup time.

Launches `python -m studio.server` as a subprocess with an empty temporary
data folder and no AI key (matching how existing tests run), then polls
`/healthz` until it answers. Records wall time and the process RSS at the
moment healthz first responds.

Nothing of the application is imported or modified in this process; the
server runs in its own interpreter. Requires ffmpeg (checked by the server's
startup gate) but no network, no AI key, no speech model download.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, ".")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench_common import BenchmarkResult, capture_config, capture_ffmpeg, \
    capture_hardware, process_rss_mb, save_json, save_markdown

PORT = 8901
BASE = f"http://127.0.0.1:{PORT}"
STARTUP_TIMEOUT = 120  # seconds to wait for /healthz


def run() -> BenchmarkResult:
    result = BenchmarkResult("startup_time")
    result.hardware = capture_hardware()
    result.config = capture_config()
    result.ffmpeg = capture_ffmpeg()

    data = Path(tempfile.mkdtemp(prefix="rvz-bench-startup-"))
    env = {
        **os.environ,
        "PEAKCUT_DATA": str(data),
        "PEAKCUT_PORT": str(PORT),
        "PEAKCUT_PUBLIC_URL": BASE,
        "PEAKCUT_HOST": "127.0.0.1",
        "PEAKCUT_AUTO_RELOAD": "0",
        "DATABASE_URL": "",
        "PEAKCUT_ACCOUNTS": "1",
        "PEAKCUT_FETCH_MODEL": "0",      # do not download the speech model
        "PEAKCUT_UPDATE_CHECK": "0",
        "PEAKCUT_SMTP_HOST": "",
        "PEAKCUT_VERIFY_EMAIL": "1",
        "GOOGLE_CLIENT_ID": "",
        "GOOGLE_CLIENT_SECRET": "",
        "GOOGLE_CLIENT_FILE": "",
        "PYTHONUNBUFFERED": "1",
        "PEAKCUT_AI_KEY": "",
        "PEAKCUT_AI_KEY_FILE": "",
        "PEAKCUT_AI_MODELS": "",
        "PEAKCUT_UPLOAD_PART_MB": "5",
        "PEAKCUT_MAX_UPLOAD_MB": "64",
    }
    # Stand-in AI so the server accepts jobs without a real key (same as tests).
    env.update(PEAKCUT_AI_PROVIDER="ollama",
               PEAKCUT_AI_MODELS="test-model",
               PEAKCUT_AI_BASE_URL="http://127.0.0.1:9/v1")

    log_path = data / "server.log"
    started = time.perf_counter()
    health_ok = False
    health_rss_mb = None
    error = None

    try:
        with log_path.open("w", encoding="utf-8") as log:
            server = subprocess.Popen(
                [sys.executable, "-m", "studio.server"],
                cwd=Path(__file__).resolve().parent.parent,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        try:
            # Poll /healthz until it answers or the process dies.
            while time.perf_counter() - started < STARTUP_TIMEOUT:
                if server.poll() is not None:
                    error = f"server exited early with code {server.returncode}"
                    break
                try:
                    with urllib.request.urlopen(BASE + "/healthz", timeout=2) as r:
                        if r.status == 200:
                            health_ok = True
                            health_rss_mb = process_rss_mb()
                            break
                except Exception:
                    pass
                time.sleep(0.5)
            if not health_ok and not error:
                error = "server did not answer /healthz within timeout"
        finally:
            server.terminate()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=15)
    except Exception as exc:  # noqa: BLE001
        error = f"benchmark error: {exc}"

    elapsed = time.perf_counter() - started
    result.metrics = {
        "startup_wall_seconds": round(elapsed, 3),
        "healthz_ok": health_ok,
        "healthz_rss_mb": round(health_rss_mb, 2) if health_rss_mb is not None else None,
        "port": PORT,
        "data_folder": str(data),
    }
    result.notes.append(
        "RSS sampled in the benchmark process, not the server process; "
        "it reflects the host's Python overhead at healthz time."
    )
    if error:
        result.passed = False
        result.failure = error
        result.notes.append(f"server log tail: {_tail(log_path)}")
    else:
        result.notes.append("matches existing test-suite environment (no key, no model download)")

    shutil.rmtree(data, ignore_errors=True)
    return result


def _tail(path: Path, lines: int = 30) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        return "\n".join(text.splitlines()[-lines:])
    except OSError:
        return "(no log)"


if __name__ == "__main__":
    r = run()
    print(json.dumps(r.to_dict(), indent=2))
    sys.exit(0 if r.passed else 1)
