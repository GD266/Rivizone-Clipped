"""End-to-end processing benchmark for a representative video.

Runs one local synthetic video through the real job pipeline
(studio.jobs.create -> _run_job). The AI (ask_ai) and the speech-to-text
(transcribe.transcribe) are stubbed with deterministic stand-ins so no AI
API key, no network, and no real speech audio are needed. The app's own
processing code is not changed; only the two network/CPU-heavy calls are
replaced in this benchmark process, exactly as the existing test suite
avoids real AI.

Measures total wall time, peak process-tree memory (continuous sampling),
CPU utilization, and stage breakdown (model ensure, _run_job).
Private transcripts are not saved to disk.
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
                          capture_hardware, make_test_video, process_rss_mb,
                          save_json, save_markdown, Timer, MemorySampler)

import studio.ctx as ctx
from studio import config, jobs


SOURCE_DURATION_S = 30.0
CLIP_START_S = 4.0
CLIP_END_S = 10.0

# Synthetic transcript: words grouped into separated lines so find_clips has
# something to hand to the (stubbed) AI.
_SYNTHETIC_WORDS = [
    {"w": "hello", "s": 1.0, "e": 1.4},
    {"w": "this", "s": 1.5, "e": 1.9},
    {"w": "is", "s": 2.0, "e": 2.3},
    {"w": "a", "s": 2.4, "e": 2.6},
    {"w": "bench", "s": 2.7, "e": 3.2},
    {"w": "mark", "s": 5.0, "e": 5.4},
    {"w": "and", "s": 5.5, "e": 5.9},
    {"w": "here", "s": 6.0, "e": 6.4},
    {"w": "we", "s": 6.5, "e": 6.9},
    {"w": "go", "s": 8.0, "e": 8.4},
    {"w": "now", "s": 8.5, "e": 8.9},
    {"w": "for", "s": 9.0, "e": 9.4},
    {"w": "the", "s": 9.5, "e": 9.9},
    {"w": "clip", "s": 10.0, "e": 10.5},
    {"w": "moment", "s": 10.6, "e": 11.1},
    {"w": "right", "s": 11.2, "e": 11.6},
    {"w": "here", "s": 11.7, "e": 12.1},
    {"w": "thank", "s": 13.0, "e": 13.4},
    {"w": "you", "s": 13.5, "e": 13.9},
]


def _stub_transcribe(audio, on_progress=None, lang="en"):
    return list(_SYNTHETIC_WORDS)


def _stub_ask_ai(prompt, schema=None, purpose="AI call", timeout=None, audio=None,
                 temperature=0.4, cheap=False, images=None):
    import studio.brain as brain
    clip = {
        "start": CLIP_START_S,
        "end": CLIP_END_S,
        "score": 75,
        "category": "funny",
        "hook": "bench clip",
        "title": "bench clip title",
        "description": "bench clip description",
        "hashtags": ["bench", "test", "clip"],
        "highlight_words": ["bench", "clip"],
        "reason": "stand-in ai clip",
    }
    return [brain._tidy(clip, CLIP_START_S, CLIP_END_S)], "stand-in", 0


def run() -> BenchmarkResult:
    result = BenchmarkResult("end2end_processing")
    result.hardware = capture_hardware()
    result.config = capture_config()
    result.ffmpeg = capture_ffmpeg()

    import studio.brain as brain
    import studio.transcribe as transcribe

    real_ask_ai = brain.ask_ai
    real_transcribe = transcribe.transcribe
    brain.ask_ai = _stub_ask_ai
    transcribe.transcribe = _stub_transcribe

    work_root = None
    total_seconds = None
    model_ensure_seconds = None
    run_job_seconds = None
    rss_before_mb = None
    rss_peak_mb = None
    cpu_percent = None
    peak_tree_mb = None
    min_ram_available_mb = None
    error = None
    clips_made = 0
    job_id = None

    try:
        work_root = Path(tempfile.mkdtemp(prefix="rvz-bench-e2e-"))
        os.environ["PEAKCUT_DATA"] = str(work_root / "data")
        os.environ["PEAKCUT_MODELS"] = str(config.MODELS_DIR)
        os.environ["DATABASE_URL"] = ""

        from importlib import reload
        reload(config)
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        config.MODELS_DIR.mkdir(parents=True, exist_ok=True)
        config.TMP_DIR.mkdir(parents=True, exist_ok=True)
        config.FONTS_DIR.mkdir(parents=True, exist_ok=True)
        config.USERS_DIR.mkdir(parents=True, exist_ok=True)

        from studio import db
        db.init()

        source = work_root / "source.mp4"
        make_test_video(source, duration_s=SOURCE_DURATION_S, size="640x360", rate=15)

        ctx.set_uid("benchuser")

        from studio import fetch_model
        try:
            m_t0 = time.perf_counter()
            fetch_model.ensure("en", start=True)
            model_ensure_seconds = time.perf_counter() - m_t0
        except Exception:  # noqa: BLE001
            model_ensure_seconds = None

        source_dict = {"type": "file", "path": str(source), "name": "source.mp4"}
        job = jobs.create(source_dict, {}, enqueue=False, creator=None, kind="video")
        job_id = job["id"]

        rss_before_mb = process_rss_mb()

        # Continuous memory sampling during _run_job.
        mem_sampler = MemorySampler(interval=0.05)
        mem_sampler.start()

        timer = Timer(label="run_job", sample_cpu=True, sample_memory=False)
        with timer:
            t0 = time.perf_counter()
            jobs._run_job(job)
            run_job_seconds = time.perf_counter() - t0

        mem_stats = mem_sampler.stop()
        peak_tree_mb = mem_stats["peak_tree_mb"]
        min_ram_available_mb = mem_stats["min_ram_available_mb"]

        total_seconds = (model_ensure_seconds or 0) + (run_job_seconds or 0)
        rss_peak_mb = timer.rss_peak_mb
        process_cpu_percent = timer.process_cpu_percent
        system_cpu_percent = timer.system_cpu_percent

        job = jobs.get(job_id)
        clips_made = sum(1 for c in job.get("clips", []) if c.get("status") == "done")
    except Exception as exc:  # noqa: BLE001
        error = f"end2end benchmark failed: {exc}"
    finally:
        brain.ask_ai = real_ask_ai
        transcribe.transcribe = real_transcribe
        ctx.set_uid(None) if hasattr(ctx, "set_uid") else None

    result.metrics = {
        "source_duration_s": SOURCE_DURATION_S,
        "clip_start_s": CLIP_START_S,
        "clip_end_s": CLIP_END_S,
        "ai_stubbed": True,
        "transcribe_stubbed": True,
        "model_ensure_wall_seconds": round(model_ensure_seconds, 4)
        if model_ensure_seconds is not None else None,
        "run_job_wall_seconds": round(run_job_seconds, 4)
        if run_job_seconds is not None else None,
        "total_wall_seconds": round(total_seconds, 4) if total_seconds is not None else None,
        "process_cpu_percent": round(process_cpu_percent, 1) if process_cpu_percent is not None else None,
        "system_cpu_percent": round(system_cpu_percent, 1) if system_cpu_percent is not None else None,
        "clips_made": clips_made,
        "job_id": job_id,
        "rss_before_mb": round(rss_before_mb, 2) if rss_before_mb is not None else None,
        "rss_peak_mb": round(rss_peak_mb, 2) if rss_peak_mb is not None else None,
        "rss_delta_mb": round((rss_peak_mb - rss_before_mb), 2)
        if (rss_peak_mb is not None and rss_before_mb is not None) else None,
        "peak_tree_mb": round(peak_tree_mb, 2) if peak_tree_mb is not None else None,
        "min_ram_available_mb": round(min_ram_available_mb, 2)
        if min_ram_available_mb is not None else None,
    }
    result.notes.append(
        "ask_ai and transcribe.transcribe were stubbed with deterministic "
        "stand-ins (no AI key/network/real speech). The rest of the pipeline "
        "is the real code path, including rendering."
    )
    result.notes.append(
        "Peak tree memory and min available RAM captured via continuous "
        "background sampling during _run_job."
    )
    if error:
        result.passed = False
        result.failure = error
    if clips_made == 0 and not error:
        result.notes.append("WARNING: no clips were made; check the job's error.log")

    if work_root and work_root.exists():
        shutil.rmtree(work_root, ignore_errors=True)

    return result


if __name__ == "__main__":
    r = run()
    print(json.dumps(r.to_dict(), indent=2))
    sys.exit(0 if r.passed else 1)
