"""Measure transcription time using a synthetic speech-like audio sample.

Loads the sherpa-onnx English speech model (Parakeet 0.6B int8) the same way
the application does (studio.transcribe._new), runs transcription on a
speech-like audio sample, and records wall time, process RSS delta,
CPU utilization, and peak memory.

IMPORTANT: No real English speech recording is available in this environment
and no network is used for benchmarking, so the input is a synthetic
speech-like waveform (amplitude-modulated tones with formants). It does NOT
produce recognizable words from the speech recognizer. Transcription accuracy
is therefore NOT measured and word_count will be 0. Real-time factor reflects
decode speed on non-speech audio only.

Model loading is measured separately from transcription. Peak process-tree
memory (Python + ffmpeg children) is captured via continuous background
sampling. Private transcripts are not saved to disk.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, ".")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench_common import (BenchmarkResult, capture_config, capture_ffmpeg,
                          capture_hardware, make_test_audio,
                          process_rss_mb, save_json, save_markdown, Timer,
                          MemorySampler)

from studio import config, transcribe

AUDIO_DURATION_S = 30.0
AUDIO_SAMPLE_RATE = 16000


def run() -> BenchmarkResult:
    result = BenchmarkResult("transcription_time")
    result.hardware = capture_hardware()
    result.config = capture_config()
    result.ffmpeg = capture_ffmpeg()

    model_dir = config.ASR_MODEL_DIR
    stand_in = False
    error = None
    rec = None

    def ensure_model() -> bool:
        nonlocal stand_in
        if fetch_model_ready():
            return True
        if os.environ.get("PEAKCUT_FETCH_MODEL", "1") != "0":
            try:
                from studio import fetch_model
                fetch_model.ensure("en", start=True)
                return fetch_model_ready()
            except Exception:  # noqa: BLE001
                pass
        stand_in = True
        try:
            shutil.rmtree(model_dir, ignore_errors=True)
            model_dir.mkdir(parents=True, exist_ok=True)
            _install_stand_in(model_dir)
            return True
        except Exception:  # noqa: BLE001
            return False

    def fetch_model_ready() -> bool:
        from studio import fetch_model
        return fetch_model.ready("en")

    def _install_stand_in(d: Path) -> None:
        import io
        import tarfile
        buf = tempfile.mkdtemp(prefix="pc-tar-")
        src = Path(buf) / config.ASR_MODEL_NAME
        src.mkdir()
        for n in ("tokens.txt", "encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx"):
            (src / n).write_bytes(b"stand-in-model-bytes")
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:bz2") as t:
            t.add(src, arcname=config.ASR_MODEL_NAME)
        with tarfile.open(fileobj=io.BytesIO(out.getvalue()), mode="r:bz2") as t:
            for m in t.getmembers():
                if (m.isfile() or m.isdir()) and not m.name.startswith(("/", "..")) \
                        and ".." not in m.name.split("/"):
                    t.extract(m, d)
        inner = d / config.ASR_MODEL_NAME
        if inner.is_dir():
            for item in inner.iterdir():
                shutil.move(str(item), str(d / item.name))
            inner.rmdir()

    load_seconds = None
    transcribe_seconds = None
    rss_before_mb = None
    rss_after_mb = None
    rss_delta_mb = None
    cpu_percent = None
    word_count = 0
    audio_path = None
    peak_tree_mb = None
    min_ram_available_mb = None

    try:
        audio_path = Path(tempfile.mkdtemp(prefix="rvz-bench-transcribe-")) / "sample.wav"
        make_test_audio(audio_path, duration_s=AUDIO_DURATION_S,
                        sample_rate=AUDIO_SAMPLE_RATE)

        import soundfile as sf
        audio, sr = sf.read(str(audio_path), dtype="int16")
        assert sr == AUDIO_SAMPLE_RATE

        model_ok = ensure_model()
        if not model_ok:
            raise RuntimeError("speech model could not be made ready")

        # Measure model load time separately from transcription.
        t0 = time.perf_counter()
        rec = transcribe._new("en")
        load_seconds = time.perf_counter() - t0

        # Continuous memory sampling during transcription.
        mem_sampler = MemorySampler(interval=0.05)
        mem_sampler.start()

        rss_before_mb = process_rss_mb()
        timer = Timer(label="transcribe", sample_cpu=True, sample_memory=False)
        with timer:
            words = transcribe.transcribe(audio, lang="en")
        transcribe_seconds = timer.wall_seconds
        process_cpu_percent = timer.process_cpu_percent
        system_cpu_percent = timer.system_cpu_percent

        mem_stats = mem_sampler.stop()
        peak_tree_mb = mem_stats["peak_tree_mb"]
        min_ram_available_mb = mem_stats["min_ram_available_mb"]

        rss_after_mb = process_rss_mb()
        rss_delta_mb = rss_after_mb - rss_before_mb
        word_count = len(words)

        if rec is not None:
            transcribe._give_back(rec, "en")
    except Exception as exc:  # noqa: BLE001
        error = f"transcription benchmark failed: {exc}"
        if rec is not None:
            try:
                transcribe._give_back(rec, "en")
            except Exception:
                pass

    result.metrics = {
        "audio_duration_s": AUDIO_DURATION_S,
        "audio_sample_rate": AUDIO_SAMPLE_RATE,
        "audio_type": "synthetic-speech-like",
        "audio_is_real_speech": False,
        "model_name": config.ASR_MODEL_NAME,
        "model_stand_in": stand_in,
        "load_wall_seconds": round(load_seconds, 4) if load_seconds is not None else None,
        "transcribe_wall_seconds": round(transcribe_seconds, 4) if transcribe_seconds is not None else None,
        "real_time_factor": (round(AUDIO_DURATION_S / transcribe_seconds, 3)
                             if transcribe_seconds else None),
        "process_cpu_percent": round(process_cpu_percent, 1) if process_cpu_percent is not None else None,
        "system_cpu_percent": round(system_cpu_percent, 1) if system_cpu_percent is not None else None,
        "word_count": word_count,
        "transcription_accuracy": None,
        "accuracy_note": "Synthetic audio is not recognizable speech; accuracy not measured.",
        "rss_before_mb": round(rss_before_mb, 2) if rss_before_mb is not None else None,
        "rss_after_mb": round(rss_after_mb, 2) if rss_after_mb is not None else None,
        "rss_delta_mb": round(rss_delta_mb, 2) if rss_delta_mb is not None else None,
        "peak_tree_mb": round(peak_tree_mb, 2) if peak_tree_mb is not None else None,
        "min_ram_available_mb": round(min_ram_available_mb, 2) if min_ram_available_mb is not None else None,
    }
    result.notes.append(
        "RSS delta and CPU are this benchmark process only; real_time_factor = "
        "audio seconds divided by wall seconds."
    )
    result.notes.append(
        "SYNTHETIC AUDIO: no real English speech recording is available locally "
        "and no network is used for benchmarking. The input is a synthetic "
        "speech-like waveform. Word count is 0 and accuracy is not measured; "
        "do not use this result for transcription quality claims."
    )
    if stand_in:
        result.notes.append(
            "STAND-IN MODEL: tiny stand-in used; real_time_factor is loader/"
            "decode overhead only, not representative of the 480 MB model."
        )
    if error:
        result.passed = False
        result.failure = error
    elif stand_in:
        result.notes.append("stand-in load completed; treat as loader-overhead baseline only")

    if stand_in:
        shutil.rmtree(model_dir, ignore_errors=True)
    if audio_path and audio_path.parent.exists():
        shutil.rmtree(audio_path.parent, ignore_errors=True)

    return result


if __name__ == "__main__":
    r = run()
    print(json.dumps(r.to_dict(), indent=2))
    sys.exit(0 if r.passed else 1)
