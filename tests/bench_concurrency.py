"""Concurrency benchmark: compare one vs two active video jobs.

Runs the real job pipeline (studio.jobs._run_job) with stubbed AI and
transcription (no API key, no network, no real speech). Compares:

  - One active video job
  - Two active video jobs concurrently (under the 8 GB profile defaults)

Measures:
  - Individual job duration (wall seconds per job)
  - Aggregate wall time (elapsed from start of first job to end of last)
  - Aggregate throughput = completed clips / aggregate wall time
  - Throughput improvement ratio = (two_jobs throughput) / (one_job throughput)
  - Peak process-tree memory (continuous sampling)
  - CPU utilization

Does not modify concurrency settings during this phase.

This is process-local RSS + ffmpeg child memory measured via continuous
background sampling.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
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

# Synthetic transcript: enough separated lines so find_clips has something to
# hand to the (stubbed) AI.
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


def _setup_data_folder() -> Path:
    """Create a temp data folder with config paths re-pointed. Returns path."""
    work_root = Path(tempfile.mkdtemp(prefix="rvz-bench-conc-"))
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
    return work_root


def _make_source(work_root: Path, name: str) -> Path:
    source = work_root / f"source_{name}.mp4"
    make_test_video(source, duration_s=SOURCE_DURATION_S, size="640x360", rate=15)
    return source


def _run_one_job(work_root: Path, name: str, uid: str,
                 mem_sampler: MemorySampler) -> dict:
    """Run one job through _run_job and return duration, clips made, peak RSS."""
    source = _make_source(work_root, name)
    ctx.set_uid(uid)

    from studio import fetch_model
    try:
        fetch_model.ensure("en", start=True)
    except Exception:  # noqa: BLE001
        pass

    import studio.brain as brain
    import studio.transcribe as transcribe
    real_ask_ai = brain.ask_ai
    real_transcribe = transcribe.transcribe
    brain.ask_ai = _stub_ask_ai
    transcribe.transcribe = _stub_transcribe

    job_id = None
    total_seconds = None
    rss_before = None
    rss_peak = None
    error = None
    clips_made = 0

    try:
        source_dict = {"type": "file", "path": str(source), "name": f"source_{name}.mp4"}
        job = jobs.create(source_dict, {}, enqueue=False, creator=None, kind="video")
        job_id = job["id"]

        rss_before = process_rss_mb()
        t0 = time.perf_counter()
        jobs._run_job(job)
        total_seconds = time.perf_counter() - t0
        rss_peak = process_rss_mb()

        job = jobs.get(job_id)
        clips_made = sum(1 for c in job.get("clips", []) if c.get("status") == "done")
    except Exception as exc:  # noqa: BLE001
        error = f"job {name} failed: {exc}"
    finally:
        brain.ask_ai = real_ask_ai
        transcribe.transcribe = real_transcribe

    return {
        "name": name,
        "job_id": job_id,
        "wall_seconds": round(total_seconds, 4) if total_seconds is not None else None,
        "clips_made": clips_made,
        "rss_before_mb": round(rss_before, 2) if rss_before is not None else None,
        "rss_peak_mb": round(rss_peak, 2) if rss_peak is not None else None,
        "error": error,
    }


def run() -> BenchmarkResult:
    result = BenchmarkResult("concurrency_jobs")
    result.hardware = capture_hardware()
    result.config = capture_config()
    result.ffmpeg = capture_ffmpeg()

    error = None
    scenarios = []

    for scenario_name, num_jobs in (("one_job", 1), ("two_jobs", 2)):
        work_root = None
        try:
            work_root = _setup_data_folder()
            mem_sampler = MemorySampler(interval=0.05)
            mem_sampler.start()

            timer = Timer(label=f"concurrency-{scenario_name}",
                          sample_cpu=True, sample_memory=False)
            with timer:
                if num_jobs == 1:
                    job_results = [_run_one_job(work_root, "a", "bench_user_1",
                                                mem_sampler)]
                else:
                    with ThreadPoolExecutor(max_workers=2) as ex:
                        futures = [
                            ex.submit(_run_one_job, work_root, f"job{i}",
                                      f"bench_user_{i+1}", mem_sampler)
                            for i in range(num_jobs)
                        ]
                        job_results = [f.result() for f in futures]

            mem_stats = mem_sampler.stop()

            individual_durations = [j["wall_seconds"] for j in job_results
                                    if j["wall_seconds"] is not None]
            total_clips = sum(j["clips_made"] for j in job_results)
            aggregate_wall = timer.wall_seconds
            aggregate_throughput = (total_clips / aggregate_wall
                                    if aggregate_wall and aggregate_wall > 0
                                    else None)

            scenario = {
                "name": scenario_name,
                "num_jobs": num_jobs,
                "individual_job_durations_s": [round(d, 4) for d in individual_durations],
                "aggregate_wall_seconds": round(aggregate_wall, 4) if aggregate_wall else None,
                "total_clips_completed": total_clips,
                "aggregate_throughput_clips_per_sec": round(aggregate_throughput, 6)
                if aggregate_throughput is not None else None,
                "process_cpu_percent": round(timer.process_cpu_percent, 1)
                if timer.process_cpu_percent is not None else None,
                "system_cpu_percent": round(timer.system_cpu_percent, 1)
                if timer.system_cpu_percent is not None else None,
                "peak_tree_mb": round(mem_stats["peak_tree_mb"], 2)
                if mem_stats["peak_tree_mb"] is not None else None,
                "min_ram_available_mb": round(mem_stats["min_ram_available_mb"], 2)
                if mem_stats["min_ram_available_mb"] is not None else None,
                "jobs": job_results,
            }
            scenarios.append(scenario)

            for jr in job_results:
                if jr["error"]:
                    error = jr["error"]
                    break
        except Exception as exc:  # noqa: BLE001
            error = f"scenario {scenario_name} failed: {exc}"
        finally:
            if work_root and work_root.exists():
                shutil.rmtree(work_root, ignore_errors=True)

    # Derived metrics
    one = next((s for s in scenarios if s["name"] == "one_job"), None)
    two = next((s for s in scenarios if s["name"] == "two_jobs"), None)
    throughput_ratio = None
    if (one and two
            and one["aggregate_throughput_clips_per_sec"] is not None
            and two["aggregate_throughput_clips_per_sec"] is not None):
        throughput_ratio = round(
            two["aggregate_throughput_clips_per_sec"]
            / one["aggregate_throughput_clips_per_sec"], 3)

    result.metrics = {
        "source_duration_s": SOURCE_DURATION_S,
        "scenarios": scenarios,
        "throughput_ratio_two_vs_one": throughput_ratio,
        "throughput_formula": "completed_clips / aggregate_wall_seconds",
    }
    result.notes.append(
        "STUBBED PIPELINE: AI (ask_ai) and transcription (transcribe.transcribe) "
        "are replaced with deterministic stand-ins. No AI key, network, or real "
        "speech is used. Throughput figures reflect only the stubbed pipeline and "
        "MUST NOT be interpreted as real-world production throughput."
    )
    result.notes.append(
        "Throughput = completed clips / aggregate wall time. Individual job "
        "duration increases under concurrency due to CPU contention on a "
        "2-core machine, but aggregate throughput can still improve because "
        "multiple clips complete in the same wall-clock window."
    )
    if error:
        result.passed = False
        result.failure = error

    return result


if __name__ == "__main__":
    r = run()
    print(json.dumps(r.to_dict(), indent=2))
    sys.exit(0 if r.passed else 1)
