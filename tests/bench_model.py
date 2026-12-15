"""Measure speech-model load time and memory.

Loads the sherpa-onnx English speech model (Parakeet 0.6B int8) the same way
the application does (studio.transcribe._new), recording wall time and the
process RSS delta. This measures *this process's* RSS, not total system RAM.

If the real 480 MB model is not present and cannot be downloaded (no network),
the benchmark falls back to a tiny stand-in model (same four-file layout),
clearly flagged as `model_stand_in: true`. A stand-in measures loader
overhead only, not the real model's footprint, and is reported as such.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import time
from pathlib import Path

sys.path.insert(0, ".")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench_common import (BenchmarkResult, capture_config, capture_ffmpeg,
                          capture_hardware, process_rss_mb, save_json,
                          save_markdown)

from studio import config, fetch_model, transcribe


def _make_stand_in_archive() -> bytes:
    """Tiny stand-in model archive with the four expected files."""
    buf = tempfile.mkdtemp(prefix="pc-tar-")
    src = Path(buf) / config.ASR_MODEL_NAME
    src.mkdir()
    for n in ("tokens.txt", "encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx"):
        (src / n).write_bytes(b"stand-in-model-bytes")
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:bz2") as t:
        t.add(src, arcname=config.ASR_MODEL_NAME)
    return out.getvalue()


def run() -> BenchmarkResult:
    result = BenchmarkResult("speech_model_load")
    result.hardware = capture_hardware()
    result.config = capture_config()
    result.ffmpeg = capture_ffmpeg()

    model_dir = config.ASR_MODEL_DIR
    stand_in = False
    download_attempted = False
    downloaded = False

    # If the real model isn't ready, attempt a one-time download (respects
    # PEAKCUT_FETCH_MODEL; network may be unavailable).
    if not fetch_model.ready("en"):
        if os.environ.get("PEAKCUT_FETCH_MODEL", "1") != "0":
            download_attempted = True
            try:
                fetch_model.ensure("en", start=True)
                downloaded = fetch_model.ready("en")
            except Exception:  # noqa: BLE001 - network may be unavailable
                downloaded = False
        if not downloaded:
            stand_in = True
            # Install a stand-in so loader overhead can still be measured.
            try:
                shutil.rmtree(model_dir, ignore_errors=True)
                model_dir.mkdir(parents=True, exist_ok=True)
                archive = _make_stand_in_archive()
                with tarfile.open(fileobj=io.BytesIO(archive), mode="r:bz2") as t:
                    for m in t.getmembers():
                        if (m.isfile() or m.isdir()) and not m.name.startswith(("/", "..")) \
                                and ".." not in m.name.split("/"):
                            t.extract(m, model_dir)
                # flatten: archive contains the model folder already named correctly
                inner = model_dir / config.ASR_MODEL_NAME
                if inner.is_dir():
                    for item in inner.iterdir():
                        shutil.move(str(item), str(model_dir / item.name))
                    inner.rmdir()
            except Exception:  # noqa: BLE001
                stand_in = True

    ready_now = fetch_model.ready("en")
    load_seconds = None
    rss_before_mb = None
    rss_after_mb = None
    rss_delta_mb = None
    error = None

    try:
        rss_before_mb = process_rss_mb()
        t0 = time.perf_counter()
        rec = transcribe._new("en")
        load_seconds = time.perf_counter() - t0
        rss_after_mb = process_rss_mb()
        rss_delta_mb = rss_after_mb - rss_before_mb
        # Give the recognizer back to the pool so nothing leaks.
        transcribe._give_back(rec, "en")
    except Exception as exc:  # noqa: BLE001
        error = f"model load failed: {exc}"

    result.metrics = {
        "model_name": config.ASR_MODEL_NAME,
        "model_dir": str(model_dir),
        "real_model_ready": (not stand_in) and ready_now,
        "model_stand_in": stand_in,
        "download_attempted": download_attempted,
        "download_succeeded": downloaded,
        "load_wall_seconds": round(load_seconds, 4) if load_seconds is not None else None,
        "rss_before_mb": round(rss_before_mb, 2) if rss_before_mb is not None else None,
        "rss_after_mb": round(rss_after_mb, 2) if rss_after_mb is not None else None,
        "rss_delta_mb": round(rss_delta_mb, 2) if rss_delta_mb is not None else None,
    }
    result.notes.append(
        "RSS delta is this benchmark process only; the server process would "
        "show its own baseline plus the model."
    )
    if stand_in:
        result.notes.append(
            "STAND-IN MODEL: the real 480 MB model was not available, so a "
            "tiny stand-in was used. This measures loader overhead only and "
            "is NOT a measure of the real model's memory footprint."
        )
    if error:
        result.passed = False
        result.failure = error
    elif stand_in:
        result.notes.append("stand-in load completed; treat as loader-overhead baseline only")

    # Clean up stand-in so we leave no artifacts.
    if stand_in:
        shutil.rmtree(model_dir, ignore_errors=True)

    return result


if __name__ == "__main__":
    r = run()
    print(json.dumps(r.to_dict(), indent=2))
    sys.exit(0 if r.passed else 1)
