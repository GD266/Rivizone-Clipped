"""Measure FFmpeg rendering time for a fixed test video, comparing encoders.

Creates a deterministic synthetic video, then renders a 9:16 clip with ASS
word captions through studio.render.render_clip (the same code path used for
real clips). Runs each encoder (h264_qsv then libx264) on identical source
media across multiple runs with warm-up, recording wall time, process RSS
delta, ffmpeg child memory (continuous sampling), CPU utilization, output
size, and the encoder actually selected.

QSV initialization: render_clip tries h264_qsv first if _qsv_ok is not False;
_qsv_ok starts as None (untried), is set True on first successful QSV encode,
or False on first QSV failure. Once False, QSV is skipped for the lifetime
of the process. On this hardware QSV initialization typically fails
(intel UHD + Quick Sync may not expose a compatible h264_qsv session), so
libx264 is the fallback.

Process-local RSS only; ffmpeg child-process memory is reported separately
via continuous background sampling (tasklist on Windows).
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

sys.path.insert(0, ".")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench_common import (BenchmarkResult, capture_config, capture_ffmpeg,
                          capture_hardware, make_test_video, process_rss_mb,
                          save_json, save_markdown, Timer, MemorySampler)

from studio import config, render

CLIP_DURATION_S = 6.0
SOURCE_DURATION_S = 10.0
RUNS_PER_ENCODER = 3          # repeated runs for reliability
WARM_UP_RUNS = 1              # one warm-up before timed runs

_FORCE_QSV = "h264_qsv"
_FORCE_X264 = "libx264"


def _fixed_ass() -> str:
    """A minimal valid ASS script with one caption event."""
    return (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {config.OUT_W}\n"
        f"PlayResY: {config.OUT_H}\n"
        "WrapStyle: 2\n"
        "ScaledBorderAndShadow: yes\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Cap,Poppins ExtraBold,100,&H00FFFFFF,&H00FFFFFF,&H00000000,"
        "&H70000000,0,0,0,0,100,100,0,0,1,5,4,5,0,0,0,1\n"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
        "Effect, Text\n"
        f"Dialogue: 1,0:00:00.50,0:00:02.50,Cap,,0,0,0,,bench caption test\n"
    )


def _render_once(source: Path, out_dir: Path, name: str, words: list,
                 look: dict, clip: dict, force_encoder: Optional[str]) -> dict:
    """Render once with an optional forced encoder, returning metrics.

    The actual encoder used is determined from render_clip's post-call
    _qsv_ok state: True means QSV was used and succeeded, False means
    libx264 was used (either forced or QSV fell back). When force_encoder
    is QSV and _qsv_ok ends as False, QSV initialization failed and libx264
    was the fallback — in that case the QSV result is reported as null.
    """
    import studio.render as render_mod

    old_qsv = render_mod._qsv_ok
    try:
        if force_encoder == _FORCE_QSV:
            render_mod._qsv_ok = True      # allow QSV attempt
        elif force_encoder == _FORCE_X264:
            render_mod._qsv_ok = False     # skip QSV, use libx264

        mem_sampler = MemorySampler(interval=0.05)
        mem_sampler.start()

        timer = Timer(label=f"render-{force_encoder or 'default'}",
                      sample_cpu=True, sample_memory=False)
        with timer:
            out = render_mod.render_clip(
                source, out_dir, name, clip, words,
                src_w=640, src_h=360, extras={},
            )

        mem_stats = mem_sampler.stop()

        # Determine actual encoder from post-render _qsv_ok state.
        #   _qsv_ok is True   → QSV was used successfully
        #   _qsv_ok is False   → libx264 was used (QSV skipped or failed)
        #   _qsv_ok is None    → should not happen after a render call
        if render_mod._qsv_ok is True:
            actual_encoder = "h264_qsv"
        else:
            actual_encoder = "libx264"

        # If QSV was forced but libx264 was actually used, QSV initialization
        # failed. Report QSV result as null (not a successful QSV timing).
        qsv_failed = (force_encoder == _FORCE_QSV and actual_encoder == "libx264")

        return {
            "encoder_forced": force_encoder,
            "encoder_actual": actual_encoder,
            "qsv_failed": qsv_failed,
            "wall_seconds": None if qsv_failed else (
                round(timer.wall_seconds, 4) if timer.wall_seconds else None),
            "process_cpu_percent": None if qsv_failed else (
                round(timer.process_cpu_percent, 1)
                if timer.process_cpu_percent is not None else None),
            "system_cpu_percent": None if qsv_failed else (
                round(timer.system_cpu_percent, 1)
                if timer.system_cpu_percent is not None else None),
            "rss_before_mb": round(timer.rss_start_mb, 2) if timer.rss_start_mb is not None else None,
            "rss_after_mb": round(timer.rss_peak_mb, 2) if timer.rss_peak_mb is not None else None,
            "peak_tree_mb": round(mem_stats["peak_tree_mb"], 2) if mem_stats["peak_tree_mb"] is not None else None,
            "min_ram_available_mb": round(mem_stats["min_ram_available_mb"], 2) if mem_stats["min_ram_available_mb"] is not None else None,
            "output_file": None if qsv_failed else out.get("file"),
        }
    finally:
        render_mod._qsv_ok = old_qsv


def run() -> BenchmarkResult:
    result = BenchmarkResult("ffmpeg_render_time")
    result.hardware = capture_hardware()
    result.config = capture_config()
    result.ffmpeg = capture_ffmpeg()

    error = None
    renders = []
    work_root = None
    qsv_available = None  # None=untried, True=QSV works, False=QSV init failed

    try:
        work_root = Path(tempfile.mkdtemp(prefix="rvz-bench-render-"))
        source = work_root / "source.mp4"
        out_dir_qsv = work_root / "clips_qsv"
        out_dir_x264 = work_root / "clips_x264"
        for d in (out_dir_qsv, out_dir_x264):
            d.mkdir(parents=True, exist_ok=True)

        make_test_video(source, duration_s=SOURCE_DURATION_S, size="640x360", rate=15)

        words = [
            {"w": "bench", "s": 0.5, "e": 1.0},
            {"w": "caption", "s": 1.0, "e": 1.6},
            {"w": "test", "s": 1.6, "e": 2.4},
        ]
        look = {"cap": {"font": "Poppins ExtraBold", "size": 100, "color": "FFFFFF",
                        "hi": "00F0FF", "key": "FFFFFF", "outline": 5, "shadow": False,
                        "pop": 100, "upper": False, "per": 3, "anim": "pop", "bg": False,
                        "bgc": "000000"},
                "hook": {"font": "Poppins ExtraBold", "size": 96, "color": "14100E",
                         "bg": True, "bgc": "FFFFFF", "show": True, "y": None},
                "layout": "blur", "y": None}

        clip = {
            "start": 0.0,
            "end": CLIP_DURATION_S,
            "hook": "bench caption test",
            "look": look,
            "captions": True,
            "highlight_words": [],
            "script": "",
            "title": "bench",
            "description": "bench",
        }

        # Warm-up run: attempt QSV to determine if it initializes on this hardware.
        # The result of this attempt determines qsv_available for all subsequent runs.
        try:
            warmup = _render_once(source, out_dir_qsv, "warmup", words, look, clip, _FORCE_QSV)
            qsv_available = (warmup["encoder_actual"] == "h264_qsv")
        except Exception:
            qsv_available = False  # QSV could not even complete a warm-up render

        # Timed runs for each encoder.
        for enc_name, out_dir in (("h264_qsv", out_dir_qsv), ("libx264", out_dir_x264)):
            run_metrics = []
            for run_idx in range(RUNS_PER_ENCODER):
                m = _render_once(source, out_dir, f"clip01_{enc_name}_run{run_idx}",
                                 words, look, clip, enc_name)
                out_path = out_dir / m["output_file"] if m.get("output_file") else None
                m["output_bytes"] = out_path.stat().st_size if out_path and out_path.exists() else None
                run_metrics.append(m)

                # For QSV: if QSV failed (encoder_actual is libx264 when QSV was forced),
                # the output is from libx264, not QSV. Don't treat missing QSV output as
                # a benchmark failure — QSV simply isn't available.
                if enc_name == _FORCE_X264:
                    if not out_path or not out_path.is_file() or out_path.stat().st_size == 0:
                        raise RuntimeError(f"render with {enc_name} run {run_idx} produced no output file")

            renders.append({
                "encoder_forced": enc_name,
                "qsv_available": qsv_available if enc_name == _FORCE_QSV else None,
                "qsv_init_failed": (enc_name == _FORCE_QSV and not qsv_available),
                "runs": run_metrics,
                "avg_wall_seconds": None if (enc_name == _FORCE_QSV and not qsv_available) else (
                    round(
                        sum(r["wall_seconds"] for r in run_metrics if r["wall_seconds"] is not None)
                        / len([r for r in run_metrics if r["wall_seconds"] is not None]), 4
                    ) if any(r["wall_seconds"] is not None for r in run_metrics) else None
                ),
                "actual_encoders_used": list({r["encoder_actual"] for r in run_metrics}),
            })

    except Exception as exc:  # noqa: BLE001
        error = f"render benchmark failed: {exc}"

    # Determine default encoder selection (unpatched _qsv_ok).
    default_encoder = None
    qsv_init_note = None
    try:
        import studio.render as render_mod
        if render_mod._qsv_ok is True:
            default_encoder = "h264_qsv"
            qsv_init_note = "QSV initialized successfully"
        elif render_mod._qsv_ok is False:
            default_encoder = "libx264"
            qsv_init_note = "QSV initialization failed on this hardware; libx264 fallback used"
        else:
            default_encoder = "libx264 (untried)"
            qsv_init_note = "QSV not yet tried in this process"
    except Exception:
        pass

    result.metrics = {
        "source_duration_s": SOURCE_DURATION_S,
        "clip_duration_s": CLIP_DURATION_S,
        "source_size": "640x360@15fps",
        "output_size": f"{config.OUT_W}x{config.OUT_H}@{config.OUT_FPS}fps",
        "default_encoder": default_encoder,
        "qsv_init_note": qsv_init_note,
        "qsv_available": qsv_available,
        "runs_per_encoder": RUNS_PER_ENCODER,
        "renders": renders,
    }
    result.notes.append(
        "RSS/CPU are this benchmark process only; peak tree memory and min "
        "available RAM are captured via continuous background sampling. "
        "QSV availability is determined by actually attempting a QSV render: "
        "if QSV initialization fails, QSV results are reported as null and "
        "libx264 timing is reported instead. _qsv_ok is patched per render to "
        "force the intended encoder path; the actual encoder used is recorded "
        "from post-render _qsv_ok state. Never reports QSV timing when the "
        "actual encoder was libx264."
    )
    if error:
        result.passed = False
        result.failure = error

    if work_root and work_root.exists():
        shutil.rmtree(work_root, ignore_errors=True)

    return result


if __name__ == "__main__":
    r = run()
    print(json.dumps(r.to_dict(), indent=2))
    sys.exit(0 if r.passed else 1)
