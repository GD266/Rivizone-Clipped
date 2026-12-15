"""Run the RiviZone Phase 3 performance benchmarks.

Usage:
    python tests/run_benchmarks.py [--out-dir <folder>] [--only <name> ...]

Runs each benchmark module as a subprocess so measurements are isolated:
  bench_startup    - application startup time to /healthz
  bench_model      - speech model load time + RSS delta
  bench_transcribe - transcription time for a synthetic speech-like sample
  bench_render     - FFmpeg 9:16 render time (h264_qsv vs libx264)
  bench_end2end    - end-to-end job pipeline on a synthetic video
  bench_concurrency- one vs two active video jobs (8 GB profile defaults)

Each benchmark writes its own JSON result; this runner aggregates them into
a single structured JSON file and a readable Markdown report in --out-dir
(default: benchmarks/).

No existing test or application file is modified. No AI key or network is
required (stand-in AI and optional stand-in model are used when the real
480 MB speech model cannot be downloaded).

Benchmarks run in separate subprocesses so that model memory loaded by one
benchmark cannot contaminate subsequent measurements. Baseline and peak
memory are recorded separately for each benchmark.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, ".")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

BENCHMARKS = [
    "bench_startup",
    "bench_model",
    "bench_transcribe",
    "bench_render",
    "bench_end2end",
    "bench_concurrency",
]


def _run_benchmark_module(name: str) -> dict:
    """Run a benchmark module in an isolated subprocess and return its result dict."""
    started = time.perf_counter()
    try:
        proc = subprocess.run(
            [sys.executable, f"tests/{name}.py"],
            capture_output=True, text=True, timeout=600,
            cwd=Path(__file__).resolve().parent.parent,
        )
        wall = time.perf_counter() - started
        if proc.returncode != 0:
            return {
                "name": name,
                "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "hardware": {},
                "config": {},
                "ffmpeg": {},
                "metrics": {"subprocess_wall_seconds": round(wall, 3)},
                "notes": [f"subprocess exited with code {proc.returncode}"],
                "passed": False,
                "failure": proc.stderr[-2000:] if proc.stderr else "subprocess failed",
            }
        # Parse the JSON result printed by the module (compact single-line output).
        import json as _json
        stdout_text = proc.stdout.strip()
        if not stdout_text:
            return {
                "name": name,
                "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "hardware": {},
                "config": {},
                "ffmpeg": {},
                "metrics": {"subprocess_wall_seconds": round(wall, 3)},
                "notes": ["subprocess produced no stdout output"],
                "passed": False,
                "failure": "no stdout output from benchmark module",
            }
        result = _json.loads(stdout_text)
        result["subprocess_wall_seconds"] = round(wall, 3)
        return result
    except Exception as exc:  # noqa: BLE001
        return {
            "name": name,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "hardware": {},
            "config": {},
            "ffmpeg": {},
            "metrics": {},
            "notes": [],
            "passed": False,
            "failure": f"benchmark module raised: {exc}",
        }


def main() -> int:
    parser = argparse.ArgumentParser(description="RiviZone Phase 3 benchmarks")
    parser.add_argument("--out-dir", default="benchmarks",
                        help="folder for results.json and results.md")
    parser.add_argument("--only", nargs="*", choices=BENCHMARKS,
                        help="run only these benchmarks")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    selected = args.only or BENCHMARKS
    results = []

    for name in selected:
        print(f"\n=== {name} ===", flush=True)
        r = _run_benchmark_module(name)
        results.append(r)
        status = "PASS" if r.get("passed") else "FAIL"
        print(f"{name}: {status} in {r.get('metrics', {}).get('subprocess_wall_seconds', '?')}s",
              flush=True)
        if r.get("failure"):
            print(f"  failure: {r['failure']}", flush=True)

    # aggregate JSON
    json_path = out_dir / "results.json"
    with json_path.open("w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)

    # aggregate Markdown
    lines = [
        "# RiviZone Performance Baseline",
        "",
        f"Generated: {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}",
        "",
        "## Summary",
        "",
    ]
    all_passed = True
    for r in results:
        status = "PASS" if r.get("passed") else "FAIL"
        if not r.get("passed"):
            all_passed = False
        lines.append(f"- **{r['name']}**: {status}")
        if r.get("failure"):
            lines.append(f"  - failure: {r['failure']}")
    lines.append("")
    lines.append("## Details")
    for r in results:
        lines.append(f"### {r['name']}")
        lines.append(f"- Started: {r.get('started_at')}")
        lines.append(f"- Passed: {r.get('passed')}")
        if r.get("failure"):
            lines.append(f"- Failure: {r['failure']}")
        if r.get("hardware"):
            lines.append("- Hardware:")
            for k, v in r["hardware"].items():
                lines.append(f"  - {k}: {v}")
        if r.get("config"):
            lines.append("- Config:")
            for k, v in r["config"].items():
                lines.append(f"  - {k}: {v}")
        if r.get("ffmpeg"):
            lines.append("- ffmpeg:")
            for k, v in r["ffmpeg"].items():
                lines.append(f"  - {k}: {v}")
        if r.get("metrics"):
            lines.append("- Metrics:")
            for k, v in r["metrics"].items():
                lines.append(f"  - {k}: {v}")
        if r.get("notes"):
            lines.append("- Notes:")
            for n in r["notes"]:
                lines.append(f"  - {n}")
        lines.append("")
    (out_dir / "results.md").write_text("\n".join(lines), encoding="utf-8")

    print(f"\nResults: {json_path}")
    print(f"Report:  {out_dir / 'results.md'}")
    print(f"Overall: {'ALL PASSED' if all_passed else 'SOME FAILED'}")
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())
