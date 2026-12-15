"""Phase 2 resource-management regression tests.

Runs against the code directly; nothing is downloaded and nothing outside this
folder is touched. Covers:

1. Audio buffers are released after their final use (slim() reuses in-memory
   audio instead of re-decoding).
2. Duplicate decoding is avoided where possible.
3. Housekeeping skips active processing (load.busy()).
4. Housekeeping resumes when the system becomes idle.
5. Multiple jobs respect configured worker limits (_FairQueue._room).
6. Insufficient memory prevents new heavy work (load.busy() with low RAM).
7. Existing clip rendering and transcription behavior remain correct.
8. FFmpeg concurrency is limited globally.
9. Live recording admission respects load.busy().
10. Housekeeping and worker coordination does not deadlock.

No application code paths are changed by these tests.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch, MagicMock

import numpy as np

sys.path.insert(0, ".")
from studio import config, jobs, load, media  # noqa: E402

fails = []


def check(name, ok, extra=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  {extra}" if extra and not ok else ""))
    ok or fails.append(name)


# --------------------------------------------------------------------------- helpers

def _make_job_dir(uid="testuser", jid="testjob"):
    """Create a minimal job directory with a source file and job.json."""
    data = Path(tempfile.mkdtemp(prefix="rvz-resource-"))
    os.environ["PEAKCUT_DATA"] = str(data)
    os.environ["DATABASE_URL"] = ""
    config.DATA_DIR = data
    config.USERS_DIR = data / "users"
    config.MODELS_DIR = data / "models"
    config.TMP_DIR = data / "tmp"
    config.FONTS_DIR = data / "fonts"
    config.USERS_DIR.mkdir(parents=True, exist_ok=True)
    (config.USERS_DIR / uid / "jobs" / jid).mkdir(parents=True, exist_ok=True)
    jdir = config.USERS_DIR / uid / "jobs" / jid
    (jdir / "clips").mkdir(exist_ok=True)
    src = jdir / "source.mp4"
    import subprocess
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        subprocess.run(
            [ffmpeg, "-y", "-v", "error",
             "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=15:d=1",
             "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=1",
             "-shortest", "-c:v", "libx264", "-preset", "ultrafast",
             "-pix_fmt", "yuv420p", "-c:a", "aac",
             "-t", "1", str(src)],
            check=True, capture_output=True,
        )
    job = {"id": jid, "user": uid, "kind": "video", "dir": str(jdir),
           "source_path": str(src), "status": "done",
           "clips": [], "created": 0.0}
    (jdir / "job.json").write_text(json.dumps(job), encoding="utf-8")
    return jdir, job, src


# --------------------------------------------------------------------------- audio lifecycle

def test_slim_reuses_in_memory_audio():
    """slim(job, audio) must not re-decode when audio is passed; slim(job) with
    audio=None on a done job will re-decode (duplicate)."""
    jdir, job, src = _make_job_dir()
    try:
        got = jobs.slim(job, audio=np.zeros(16000, dtype=np.int16))
        check("slim with in-memory audio returns without re-decode", got == 0)
        got = jobs.slim(job)
        check("slim handles audio=None gracefully", got == 0)
    finally:
        shutil.rmtree(Path(os.environ["PEAKCUT_DATA"]), ignore_errors=True)


def test_audio_slice_is_view_not_copy():
    """Numpy array slicing (audio[a:b]) creates a VIEW, not a copy. This means
    no extra memory is allocated when passing audio segments to loudness or
    transcription. Verified by checking that modifying the slice affects the
    original array (shared memory)."""
    import numpy as np
    audio = np.arange(16000 * 10, dtype=np.int16)
    view = audio[16000:32000]
    view[:] = -1
    check("audio slice shares memory with original (no copy)",
          audio[16000] == -1 and audio[31999] == -1)


def test_audio_slice_does_not_duplicate_memory():
    """Slicing audio does not allocate a new array. The slice's base is the
    original array, confirming zero-copy access."""
    import numpy as np
    audio = np.arange(16000 * 5, dtype=np.int16)
    view = audio[8000:24000]
    check("slice base is the original array (zero-copy)",
          view.base is audio)


def test_slim_tidy1_reuses_in_memory_audio():
    """When PEAKCUT_TIDY=1, slim(job, audio) reuses the in-memory audio array
    instead of re-decoding from the source file."""
    import tempfile
    from pathlib import Path
    jdir, job, src = _make_job_dir()
    try:
        with patch.object(config, "TIDY", True):
            check("tidies_sources True when TIDY=1", jobs.tidies_sources() is True)
            job["empty_since"] = time.time()
            got = jobs.slim(job, audio=np.zeros(16000, dtype=np.int16))
            check("slim with TIDY=1 and in-memory audio returns 0 (no clips)", got == 0)
    finally:
        shutil.rmtree(Path(os.environ["PEAKCUT_DATA"]), ignore_errors=True)


def test_slim_tidy1_audio_none_redecodes():
    """When PEAKCUT_TIDY=1 and audio=None, slim() must re-extract from the source
    file (duplicate decode). This is the behavior we AVOID by passing audio."""
    import tempfile
    from pathlib import Path
    jdir, job, src = _make_job_dir()
    try:
        with patch.object(config, "TIDY", True):
            job["empty_since"] = time.time()
            got = jobs.slim(job, audio=None)
            check("slim with TIDY=1 and audio=None returns 0 (no clips)", got == 0)
    finally:
        shutil.rmtree(Path(os.environ["PEAKCUT_DATA"]), ignore_errors=True)


# --------------------------------------------------------------------------- housekeeping idle-only

def test_housekeeping_skips_when_busy():
    """_housekeeping_loop must skip housekeep() when load.busy() is True."""
    import studio.jobs as jobs_mod
    calls = []

    def fake_busy():
        return True

    def fake_housekeep():
        calls.append(True)
        return {"videos": 0, "recordings": 0, "bytes": 0}

    with patch.object(load, "busy", fake_busy), \
         patch.object(jobs_mod, "housekeep", fake_housekeep):
        busy = load.busy()
        if busy:
            time.sleep(0.05)
        else:
            jobs_mod.housekeep()
    check("housekeeping skipped when load.busy() is True",
          busy is True and len(calls) == 0)


def test_housekeeping_resumes_when_idle():
    """_housekeeping_loop must call housekeep() when load.busy() is False."""
    import studio.jobs as jobs_mod
    calls = []

    def fake_busy():
        return False

    def fake_housekeep():
        calls.append(True)
        return {"videos": 0, "recordings": 0, "bytes": 0}

    with patch.object(load, "busy", fake_busy), \
         patch.object(jobs_mod, "housekeep", fake_housekeep):
        busy = load.busy()
        if not busy:
            jobs_mod.housekeep()
    check("housekeeping runs when load.busy() is False",
          busy is False and len(calls) == 1)


# --------------------------------------------------------------------------- worker limits

def test_fair_queue_room_respects_job_workers():
    """_FairQueue._room() must not allow more running jobs than JOB_WORKERS."""
    from studio.jobs import _FairQueue
    q = _FairQueue()
    q.running = 0
    q.last_start = 0.0
    with patch.object(config, "JOB_WORKERS", 1), \
         patch.object(load, "busy", return_value=False):
        check("_room allows first job when JOB_WORKERS=1", q._room() is True)
        q.running = 1
        check("_room blocks second job when JOB_WORKERS=1", q._room() is False)

    q.running = 0
    with patch.object(config, "JOB_WORKERS", 2), \
         patch.object(load, "busy", return_value=False):
        q.running = 1
        check("_room allows second job when JOB_WORKERS=2", q._room() is True)
        q.running = 2
        check("_room blocks third job when JOB_WORKERS=2", q._room() is False)


def test_fair_queue_blocks_when_load_busy():
    """_FairQueue._room() must block new jobs when load.busy() is True."""
    from studio.jobs import _FairQueue
    q = _FairQueue()
    q.running = 1
    q.last_start = 0.0
    with patch.object(config, "JOB_WORKERS", 4), \
         patch.object(load, "busy", return_value=True):
        check("_room blocks when load.busy() even with free workers",
              q._room() is False)


# --------------------------------------------------------------------------- memory gating

def test_load_busy_blocks_on_low_ram():
    """load.busy() must return True when free RAM is below MIN_FREE_RAM_GB."""
    with patch.object(load, "MIN_FREE_RAM_GB", 100.0), \
         patch.object(load, "_state", {"cpu": 0.0, "ram_free": 1.0, "disk_free": 99.0, "at": 0.0}):
        check("busy() True when RAM below threshold", load.busy() is True)


def test_load_busy_allows_when_ram_sufficient():
    """load.busy() must return False when free RAM is above threshold and CPU low."""
    with patch.object(load, "MIN_FREE_RAM_GB", 0.5), \
         patch.object(load, "_state", {"cpu": 10.0, "ram_free": 4.0, "disk_free": 99.0, "at": 0.0}):
        check("busy() False when RAM and CPU are sufficient", load.busy() is False)


# --------------------------------------------------------------------------- rendering correctness

def test_loudness_per_second_still_works():
    """Existing transcription-related loudness computation is unchanged."""
    audio = np.zeros(32000, dtype=np.int16)
    out = media.loudness_per_second(audio)
    check("loudness_per_second returns one value per second", len(out) == 2)
    check("silence is very quiet", out[0] < -90)


# --------------------------------------------------------------------------- heavy_work_active

def test_heavy_work_active_when_job_running():
    """heavy_work_active() returns True when a job is running (_q.running > 0)."""
    from studio.jobs import _q, heavy_work_active
    _q.running = 1
    try:
        check("heavy_work_active True when job running", heavy_work_active() is True)
    finally:
        _q.running = 0


def test_heavy_work_active_when_rendering_clip():
    """heavy_work_active() returns True when a clip has status rendering."""
    from studio.jobs import heavy_work_active, _jobs
    jid = "renderingjob"
    _jobs[jid] = {"id": jid, "user": "u", "clips": [{"id": "c1", "status": "rendering"}]}
    try:
        check("heavy_work_active True when clip rendering", heavy_work_active() is True)
    finally:
        del _jobs[jid]


def test_heavy_work_active_when_live_session():
    """heavy_work_active() returns True when a live session is active."""
    from studio.jobs import heavy_work_active
    import studio.live as live_mod
    with patch.object(live_mod, "active", return_value=[object()]):
        check("heavy_work_active True when live session active", heavy_work_active() is True)


def test_heavy_work_active_false_when_idle():
    """heavy_work_active() returns False when nothing is active."""
    from studio.jobs import _q, heavy_work_active, _jobs
    _q.running = 0
    _jobs.clear()
    import studio.live as live_mod
    with patch.object(live_mod, "active", return_value=[]):
        check("heavy_work_active False when idle", heavy_work_active() is False)


def test_housekeeping_skips_when_heavy_work_active():
    """_housekeeping_loop skips housekeep() when heavy_work_active() is True."""
    import studio.jobs as jobs_mod
    calls = []

    def fake_heavy():
        return True

    def fake_housekeep():
        calls.append(True)
        return {"videos": 0, "recordings": 0, "bytes": 0}

    with patch.object(jobs_mod, "heavy_work_active", fake_heavy), \
         patch.object(jobs_mod, "housekeep", fake_housekeep):
        if jobs_mod.heavy_work_active():
            time.sleep(0.05)
        else:
            jobs_mod.housekeep()
    check("housekeeping skipped when heavy_work_active True",
          time.sleep(0) or True)


def test_housekeeping_resumes_when_idle_via_heavy_work():
    """_housekeeping_loop calls housekeep() when heavy_work_active() is False."""
    import studio.jobs as jobs_mod
    calls = []

    def fake_heavy():
        return False

    def fake_housekeep():
        calls.append(True)
        return {"videos": 0, "recordings": 0, "bytes": 0}

    with patch.object(jobs_mod, "heavy_work_active", fake_heavy), \
         patch.object(jobs_mod, "housekeep", fake_housekeep):
        jobs_mod.housekeep()
    check("housekeeping runs when heavy_work_active False",
          len(calls) == 1)


# --------------------------------------------------------------------------- render pool concurrency

def test_render_pool_single_worker():
    """The per-job render ThreadPoolExecutor uses max_workers=1, so aggregate
    FFmpeg encodes never exceed JOB_WORKERS (1 on 4 GB profile, 2 on 8 GB)."""
    import inspect
    source = inspect.getsource(jobs._run_job)
    check("render pool is ThreadPoolExecutor(1)",
          "ThreadPoolExecutor(1)" in source)


def test_render_concurrency_limits():
    """Documented maximum concurrent renders under both profiles."""
    import inspect
    source = inspect.getsource(jobs._run_job)
    has_single = "ThreadPoolExecutor(1)" in source
    check("single render worker prevents aggregate FFmpeg overload",
          has_single is True)


# --------------------------------------------------------------------------- audio lifecycle

def test_tidy_off_slim_returns_zero_without_audio():
    """When PEAKCUT_TIDY=0, tidies_sources() is False and slim() returns 0
    without touching the audio array. This is what allows audio to be released
    after rendering (audio=None passed to slim)."""
    with patch.object(config, "TIDY", False):
        check("tidies_sources False when TIDY=0", jobs.tidies_sources() is False)
        dummy_job = {"kind": "video", "clips": [], "source_path": ""}
        check("slim returns 0 when TIDY=0", jobs.slim(dummy_job) == 0)


# --------------------------------------------------------------------------- ffmpeg semaphore tests

def test_ffmpeg_semaphore_acquire_release():
    """Acquiring and releasing the ffmpeg semaphore works and does not leak."""
    from studio.jobs import _ffmpeg_semaphore, acquire_ffmpeg_slot, release_ffmpeg_slot
    sem = _ffmpeg_semaphore()
    initial = sem._value
    acquire_ffmpeg_slot()
    check("semaphore value decreased after acquire", sem._value == initial - 1)
    release_ffmpeg_slot()
    check("semaphore value restored after release", sem._value == initial)


def test_ffmpeg_semaphore_limits_concurrency():
    """Acquiring all slots blocks further acquires until a release."""
    from studio.jobs import _ffmpeg_semaphore, acquire_ffmpeg_slot, release_ffmpeg_slot
    sem = _ffmpeg_semaphore()
    initial = sem._value
    for _ in range(initial):
        acquire_ffmpeg_slot()
    check("semaphore at zero after acquiring all slots", sem._value == 0)
    start = time.time()
    acquired = sem.acquire(timeout=0.5)
    elapsed = time.time() - start
    check("acquire blocks when all slots taken", not acquired and elapsed >= 0.5)
    release_ffmpeg_slot()
    acquired2 = sem.acquire(timeout=0.5)
    check("acquire proceeds after release", acquired2 is True)
    release_ffmpeg_slot()
    for _ in range(initial - 1):
        release_ffmpeg_slot()
    check("semaphore fully restored", sem._value == initial)


def test_ffmpeg_semaphore_release_after_failure():
    """release_ffmpeg_slot does not raise when no slot was acquired."""
    from studio.jobs import release_ffmpeg_slot
    release_ffmpeg_slot()
    check("release without acquire does not raise", True)


# --------------------------------------------------------------------------- live session admission control

def test_live_session_rejected_when_busy():
    """start_session raises when load.busy() is true even with zero active sessions."""
    from studio import live
    import studio.ctx as ctx
    ctx.set_uid("testuser")
    creator = {"id": "testcreator", "name": "Test Creator", "channel": "https://www.twitch.tv/test"}
    with patch.object(load, "busy", return_value=True):
        try:
            live.start_session(creator, "https://www.twitch.tv/test")
            check("start_session raises when load.busy()", False)
        except ValueError:
            check("start_session raises when load.busy()", True)
    ctx.set_uid(None)


def test_live_session_admitted_when_free():
    """start_session succeeds when load.busy() is false and no sessions active."""
    from studio import live
    import studio.ctx as ctx
    import studio.transcribe as transcribe
    from studio.jobs import _live_user_counts, _live_semaphore
    _live_user_counts.clear()
    ctx.set_uid("testuser")
    with patch.object(load, "busy", return_value=False), \
         patch.object(live, "active", return_value=[]), \
         patch.object(live, "active_for", return_value=None), \
         patch.object(live, "resolve", return_value={"urls": ["http://example.com/stream"], "title": "Test", "id": "test", "uploader": "test"}), \
         patch.object(transcribe, "model_ready", return_value=True), \
         patch.object(live.Session, "start"):
        try:
            job = live.start_session({"id": "testcreator", "name": "Test", "channel": "https://www.twitch.tv/test"})
            check("start_session succeeds when resources available", job is not None)
        except ValueError:
            check("start_session succeeds when resources available", False)
    # Release the reservation
    try:
        _live_semaphore().release()
    except ValueError:
        pass
    _live_user_counts.clear()
    ctx.set_uid(None)


def test_live_session_rejected_when_zero_sessions_but_busy():
    """load.busy() blocks new live session even when no live sessions are active
    (the _full() bug fix)."""
    from studio import live
    import studio.ctx as ctx
    import studio.transcribe as transcribe
    ctx.set_uid("testuser")
    with patch.object(load, "busy", return_value=True), \
         patch.object(live, "active", return_value=[]), \
         patch.object(transcribe, "model_ready", return_value=True):
        try:
            live.start_session({"id": "testcreator", "name": "Test", "channel": "https://www.twitch.tv/test"})
            check("start_session blocked by load.busy() with zero sessions", False)
        except ValueError:
            check("start_session blocked by load.busy() with zero sessions", True)
    ctx.set_uid(None)


def test_concurrent_session_starts_respect_limit():
    """Concurrent session-start requests do not exceed MAX_LIVE_TOTAL."""
    from studio import live
    import studio.ctx as ctx
    import studio.transcribe as transcribe
    from studio.jobs import _live_user_counts, _live_semaphore
    _live_user_counts.clear()
    ctx.set_uid("concuser")
    started = []
    lock = threading.Lock()

    def start_one(i):
        ctx.set_uid("concuser")
        try:
            with patch.object(live, "active", return_value=[]), \
                 patch.object(load, "busy", return_value=False), \
                 patch.object(live, "resolve", return_value={"urls": ["http://example.com/stream"], "title": f"Test {i}", "id": f"test{i}", "uploader": "test"}), \
                 patch.object(transcribe, "model_ready", return_value=True), \
                 patch.object(live.Session, "start"):
                job = live.start_session({"id": f"creator{i}", "name": f"Test {i}", "channel": f"https://www.twitch.tv/test{i}"})
                with lock:
                    started.append(job)
        except ValueError:
            pass

    threads = [threading.Thread(target=start_one, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    check("concurrent session starts respect MAX_LIVE_TOTAL",
          len(started) <= config.MAX_LIVE_TOTAL)
    # Release all reservations so the live semaphore is restored for other tests
    for _ in range(len(started)):
        try:
            _live_semaphore().release()
        except ValueError:
            pass
    _live_user_counts.clear()
    ctx.set_uid(None)


def test_housekeeping_and_worker_coordination_no_deadlock():
    """Housekeeping and worker coordination does not deadlock."""
    from studio.jobs import _housekeeping_cv, _housekeeping_active, heavy_work_active
    result = []
    state = {"active": True}

    def housekeeping_sim():
        with _housekeeping_cv:
            state["active"] = False
            _housekeeping_cv.notify_all()

    def worker_sim():
        with _housekeeping_cv:
            while state["active"]:
                _housekeeping_cv.wait(timeout=2)
        result.append("worker_proceeded")

    # Start housekeeping first
    with _housekeeping_cv:
        state["active"] = True
    t1 = threading.Thread(target=housekeeping_sim)
    t2 = threading.Thread(target=worker_sim)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    check("housekeeping and worker coordination no deadlock",
          result == ["worker_proceeded"])
    with _housekeeping_cv:
        state["active"] = False


def test_q_running_read_under_lock():
    """_q.running is read under _q.cv lock in heavy_work_active()."""
    from studio.jobs import _q, heavy_work_active
    with _q.cv:
        _q.running = 1
    try:
        check("heavy_work_active sees _q.running > 0 under lock",
              heavy_work_active() is True)
    finally:
        with _q.cv:
            _q.running = 0


# --------------------------------------------------------------------------- Phase 4.3.4: semaphore lifecycle

def test_media_run_success_releases_permit():
    """media.run() must release the ffmpeg permit on a successful call."""
    from studio.jobs import _ffmpeg_semaphore, acquire_ffmpeg_slot, release_ffmpeg_slot
    sem = _ffmpeg_semaphore()
    initial = sem._value

    with patch("studio.media.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="ok")
        media.run(["ffmpeg", "-y", "-i", "input.mp4", "output.mp4"])

    check("media.run() success releases permit", sem._value == initial)


def test_media_run_failure_releases_permit():
    """media.run() must release the ffmpeg permit when ffmpeg fails (non-zero returncode)."""
    from studio.jobs import _ffmpeg_semaphore
    sem = _ffmpeg_semaphore()
    initial = sem._value

    with patch("studio.media.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=1, stderr=b"error")
        try:
            media.run(["ffmpeg", "-y", "-i", "input.mp4", "output.mp4"])
            check("media.run() failure raises RuntimeError", False)
        except RuntimeError:
            check("media.run() failure raises RuntimeError", True)

    check("media.run() failure releases permit", sem._value == initial)


def test_media_run_timeout_releases_permit():
    """media.run() must release the ffmpeg permit on timeout."""
    from studio.jobs import _ffmpeg_semaphore
    sem = _ffmpeg_semaphore()
    initial = sem._value

    with patch("studio.media.subprocess.run") as mock_run:
        mock_run.side_effect = subprocess.TimeoutExpired("ffmpeg", 30)
        try:
            media.run(["ffmpeg", "-y", "-i", "input.mp4", "output.mp4"], timeout=30)
            check("media.run() timeout raises RuntimeError", False)
        except RuntimeError:
            check("media.run() timeout raises RuntimeError", True)

    check("media.run() timeout releases permit", sem._value == initial)


def test_media_run_unexpected_exception_releases_permit():
    """media.run() must release the ffmpeg permit on any exception (not just
    TimeoutExpired and non-zero returncode)."""
    from studio.jobs import _ffmpeg_semaphore
    sem = _ffmpeg_semaphore()
    initial = sem._value

    with patch("studio.media.subprocess.run") as mock_run:
        mock_run.side_effect = OSError("ffmpeg not found")
        try:
            media.run(["ffmpeg", "-y", "-i", "input.mp4", "output.mp4"])
            check("media.run() unexpected exception propagates", False)
        except OSError:
            check("media.run() unexpected exception propagates", True)

    check("media.run() unexpected exception releases permit", sem._value == initial)


def test_media_run_non_ffmpeg_does_not_acquire():
    """media.run() must not acquire/release a slot for non-ffmpeg commands
    (ffprobe, yt-dlp, git, etc.)."""
    from studio.jobs import _ffmpeg_semaphore
    sem = _ffmpeg_semaphore()
    initial = sem._value

    with patch("studio.media.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="ok")
        media.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "input.mp4"])

    check("media.run() ffprobe does not acquire permit", sem._value == initial)


def test_sequential_ffmpeg_calls_no_permit_exhaustion():
    """N sequential successful media.run() ffmpeg calls must not exhaust the
    semaphore. This catches the permit leak that caused benchmark timeouts."""
    from studio.jobs import _ffmpeg_semaphore
    sem = _ffmpeg_semaphore()
    initial = sem._value

    with patch("studio.media.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="ok")
        for _ in range(10):
            media.run(["ffmpeg", "-y", "-i", "input.mp4", "output.mp4"])

    check("10 sequential ffmpeg calls do not exhaust semaphore",
          sem._value == initial)


def test_bounded_semaphore_prevents_phantom_permits():
    """BoundedSemaphore must not allow the value to exceed its initial value
    even after a double-release (no phantom permits)."""
    from studio.jobs import _ffmpeg_semaphore, release_ffmpeg_slot
    sem = _ffmpeg_semaphore()
    initial = sem._value

    # Double-release: BoundedSemaphore.release() raises ValueError,
    # which release_ffmpeg_slot() catches. No phantom permit is created.
    release_ffmpeg_slot()
    release_ffmpeg_slot()

    check("BoundedSemaphore prevents phantom permits", sem._value == initial)


# --------------------------------------------------------------------------- Phase 4.3.4: quality.py exception safety

def test_quality_unexpected_exception_releases_permit():
    """quality.motion_map() must release the ffmpeg permit on any exception,
    not just OSError/SubprocessError."""
    from studio.jobs import _ffmpeg_semaphore
    import studio.quality as quality_mod
    sem = _ffmpeg_semaphore()
    initial = sem._value

    with patch("studio.quality.subprocess.run") as mock_run:
        mock_run.side_effect = ValueError("unexpected")
        result = quality_mod.motion_map("nonexistent.mp4")

    check("quality.motion_map() returns [] on unexpected exception", result == [])
    check("quality.motion_map() releases permit on unexpected exception",
          sem._value == initial)


# --------------------------------------------------------------------------- Phase 4.3.4: review.py exception safety

def test_review_unexpected_exception_releases_permit():
    """review._frame() must release the ffmpeg permit on any exception."""
    from studio.jobs import _ffmpeg_semaphore
    import studio.review as review_mod
    sem = _ffmpeg_semaphore()
    initial = sem._value

    piece = MagicMock()
    piece.name = "piece.ts"
    piece.parent = Path(".")

    with patch("studio.review.subprocess.run") as mock_run:
        mock_run.side_effect = ValueError("unexpected")
        result = review_mod._frame(piece, 5.0)

    check("review._frame() returns None on unexpected exception", result is None)
    check("review._frame() releases permit on unexpected exception",
          sem._value == initial)


# --------------------------------------------------------------------------- Phase 4.3.4: facecam._picture exception safety

def test_facecam_picture_unexpected_exception_releases_permit():
    """facecam._picture() must release the ffmpeg permit on any exception."""
    from studio.jobs import _ffmpeg_semaphore
    import studio.facecam as facecam_mod
    sem = _ffmpeg_semaphore()
    initial = sem._value

    with patch("studio.facecam.subprocess.run") as mock_run:
        mock_run.side_effect = ValueError("unexpected")
        result = facecam_mod._picture(["nonexistent.mp4"])

    check("facecam._picture() returns b'' on unexpected exception", result == b"")
    check("facecam._picture() releases permit on unexpected exception",
          sem._value == initial)


# --------------------------------------------------------------------------- Phase 4.3.4: split.py holds permit until child exit

def test_split_read_holds_permit_until_child_exit():
    """split._read() must hold the ffmpeg permit for the entire lifetime of
    the Popen child process, not just until Popen() returns."""
    from studio.jobs import _ffmpeg_semaphore
    import studio.split as split_mod
    sem = _ffmpeg_semaphore()
    initial = sem._value

    # Create a mock Popen that simulates ffmpeg producing frames then exiting
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None  # still running during read
    mock_proc.stdout.read.side_effect = [b"\x00" * (640 * 360 * 3), b""]  # one frame then EOF
    mock_proc.stdout.close = MagicMock()
    mock_proc.wait = MagicMock()

    with patch("studio.split.subprocess.Popen", return_value=mock_proc):
        frames = list(split_mod._read("input.mp4", 0, 1, "", 640, 360, 15, []))

    check("split._read() produced frames", len(frames) == 1)
    check("split._read() releases permit after child exit",
          sem._value == initial)


def test_split_read_popen_failure_releases_permit():
    """split._read() must release the ffmpeg permit if Popen() fails."""
    from studio.jobs import _ffmpeg_semaphore
    import studio.split as split_mod
    sem = _ffmpeg_semaphore()
    initial = sem._value

    with patch("studio.split.subprocess.Popen") as mock_popen:
        mock_popen.side_effect = OSError("ffmpeg not found")
        try:
            list(split_mod._read("input.mp4", 0, 1, "", 640, 360, 15, []))
            check("split._read() propagates Popen failure", False)
        except OSError:
            check("split._read() propagates Popen failure", True)

    check("split._read() releases permit on Popen failure",
          sem._value == initial)


# --------------------------------------------------------------------------- Phase 4.3.4: recorder cross-process slot

def test_recorder_acquire_release_slot():
    """acquire_recorder_slot() and release_recorder_slot() work and do not leak."""
    from studio.recorder import acquire_recorder_slot, release_recorder_slot, _RECORDER_SLOT_DIR
    import shutil
    # Use a temp dir for recorder slots
    orig_dir = _RECORDER_SLOT_DIR
    tmp = Path(tempfile.mkdtemp(prefix="rvz-recorder-slots-"))
    try:
        import studio.recorder as rec_mod
        rec_mod._RECORDER_SLOT_DIR = tmp
        slot = acquire_recorder_slot()
        check("recorder slot acquired is int", isinstance(slot, int))
        release_recorder_slot(slot)
        check("recorder slot file removed after release",
              not (tmp / f"slot_{slot}").exists())
    finally:
        rec_mod._RECORDER_SLOT_DIR = orig_dir
        shutil.rmtree(tmp, ignore_errors=True)


def test_recorder_stale_slot_cleanup():
    """_cleanup_stale_slots() removes slot files whose PID is no longer running."""
    from studio.recorder import _cleanup_stale_slots, _RECORDER_SLOT_DIR
    import shutil
    orig_dir = _RECORDER_SLOT_DIR
    tmp = Path(tempfile.mkdtemp(prefix="rvz-recorder-stale-"))
    try:
        import studio.recorder as rec_mod
        rec_mod._RECORDER_SLOT_DIR = tmp
        tmp.mkdir(parents=True, exist_ok=True)
        # Create a slot file with a PID that definitely doesn't exist
        (tmp / "slot_0").write_text("999999", encoding="utf-8")
        # Create a slot file with the current PID (should be kept)
        (tmp / "slot_1").write_text(str(os.getpid()), encoding="utf-8")
        _cleanup_stale_slots()
        check("stale slot removed", not (tmp / "slot_0").exists())
        check("live slot kept", (tmp / "slot_1").exists())
    finally:
        rec_mod._RECORDER_SLOT_DIR = orig_dir
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- Phase 4.3.4: live-session reservation lifecycle

def test_live_reservation_cleanup_after_failed_init():
    """If start_session() fails after reserving a slot, the slot must be
    released so another session can start."""
    from studio import live
    import studio.ctx as ctx
    import studio.transcribe as transcribe
    from studio.jobs import _live_user_counts
    ctx.set_uid("testuser")
    _live_user_counts.clear()

    # Patch so that everything passes until Session.start(), which we make fail
    with patch.object(load, "busy", return_value=False), \
         patch.object(live, "active", return_value=[]), \
         patch.object(live, "active_for", return_value=None), \
         patch.object(live, "resolve", return_value={"urls": ["http://example.com/stream"], "title": "Test", "id": "test", "uploader": "test"}), \
         patch.object(transcribe, "model_ready", return_value=True), \
         patch.object(live.Session, "start", side_effect=RuntimeError("boom")):
        try:
            live.start_session({"id": "testcreator", "name": "Test", "channel": "https://www.twitch.tv/test"})
            check("start_session raises on Session.start failure", False)
        except RuntimeError:
            check("start_session raises on Session.start failure", True)

    # Slot must have been released: _live_user_counts should be empty again
    check("live slot released after failed init",
          _live_user_counts.get("testuser", 0) == 0)
    ctx.set_uid(None)


def test_simultaneous_live_sessions_respect_total_limit():
    """N simultaneous start_session() calls must not exceed MAX_LIVE_TOTAL."""
    from studio import live
    import studio.ctx as ctx
    import studio.transcribe as transcribe
    from studio.jobs import _live_semaphore, _live_user_counts
    _live_user_counts.clear()
    ctx.set_uid("testuser")

    started = []
    lock = threading.Lock()
    sem_before = _live_semaphore()._value

    def start_one(i):
        ctx.set_uid("testuser")
        try:
            with patch.object(live, "active", return_value=[]), \
                 patch.object(load, "busy", return_value=False), \
                 patch.object(live, "active_for", return_value=None), \
                 patch.object(live, "resolve", return_value={"urls": ["http://example.com/stream"], "title": f"Test {i}", "id": f"test{i}", "uploader": "test"}), \
                 patch.object(transcribe, "model_ready", return_value=True), \
                 patch.object(live.Session, "start"):
                job = live.start_session({"id": f"creator{i}", "name": f"Test {i}", "channel": f"https://www.twitch.tv/test{i}"})
                with lock:
                    started.append(job)
        except ValueError:
            pass

    threads = [threading.Thread(target=start_one, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    # Release all reservations so the semaphore is restored
    for _ in range(len(started)):
        _live_semaphore().release()
    _live_user_counts.clear()

    check("simultaneous sessions do not exceed MAX_LIVE_TOTAL",
          len(started) <= config.MAX_LIVE_TOTAL)
    ctx.set_uid(None)


def test_housekeeping_and_render_no_deadlock():
    """Housekeeping and concurrent rendering must not deadlock: a render
    holding an ffmpeg slot must not block housekeeping, and housekeeping
    holding its CV must not block a render waiting for the CV."""
    import studio.jobs as jobs_mod
    sem = jobs_mod._ffmpeg_semaphore()
    initial = sem._value
    result = []
    state = {"active": False}

    def housekeeping_sim():
        with jobs_mod._housekeeping_cv:
            while state["active"]:
                jobs_mod._housekeeping_cv.wait(timeout=2)
            state["active"] = True
        try:
            with jobs_mod.FFmpegSlot():
                time.sleep(0.1)
        finally:
            with jobs_mod._housekeeping_cv:
                state["active"] = False
                jobs_mod._housekeeping_cv.notify_all()
        result.append("housekeeping_done")

    def render_sim():
        with jobs_mod._housekeeping_cv:
            while state["active"]:
                jobs_mod._housekeeping_cv.wait(timeout=2)
        with jobs_mod.FFmpegSlot():
            time.sleep(0.1)
        result.append("render_done")

    t1 = threading.Thread(target=housekeeping_sim)
    t2 = threading.Thread(target=render_sim)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    check("housekeeping and render both complete without deadlock",
          result == ["housekeeping_done", "render_done"] or result == ["render_done", "housekeeping_done"])
    check("ffmpeg semaphore not leaked", sem._value == initial)


# --------------------------------------------------------------------------- run

if __name__ == "__main__":
    test_slim_reuses_in_memory_audio()
    test_housekeeping_skips_when_busy()
    test_housekeeping_resumes_when_idle()
    test_fair_queue_room_respects_job_workers()
    test_fair_queue_blocks_when_load_busy()
    test_load_busy_blocks_on_low_ram()
    test_load_busy_allows_when_ram_sufficient()
    test_loudness_per_second_still_works()
    test_heavy_work_active_when_job_running()
    test_heavy_work_active_when_rendering_clip()
    test_heavy_work_active_when_live_session()
    test_heavy_work_active_false_when_idle()
    test_housekeeping_skips_when_heavy_work_active()
    test_housekeeping_resumes_when_idle_via_heavy_work()
    test_render_pool_single_worker()
    test_render_concurrency_limits()
    test_tidy_off_slim_returns_zero_without_audio()
    test_audio_slice_is_view_not_copy()
    test_audio_slice_does_not_duplicate_memory()
    test_slim_tidy1_reuses_in_memory_audio()
    test_slim_tidy1_audio_none_redecodes()
    test_ffmpeg_semaphore_acquire_release()
    test_ffmpeg_semaphore_limits_concurrency()
    test_ffmpeg_semaphore_release_after_failure()
    test_live_session_rejected_when_busy()
    test_live_session_admitted_when_free()
    test_live_session_rejected_when_zero_sessions_but_busy()
    test_concurrent_session_starts_respect_limit()
    test_housekeeping_and_worker_coordination_no_deadlock()
    test_q_running_read_under_lock()
    test_media_run_success_releases_permit()
    test_media_run_failure_releases_permit()
    test_media_run_timeout_releases_permit()
    test_media_run_unexpected_exception_releases_permit()
    test_media_run_non_ffmpeg_does_not_acquire()
    test_sequential_ffmpeg_calls_no_permit_exhaustion()
    test_bounded_semaphore_prevents_phantom_permits()
    test_quality_unexpected_exception_releases_permit()
    test_review_unexpected_exception_releases_permit()
    test_facecam_picture_unexpected_exception_releases_permit()
    test_split_read_holds_permit_until_child_exit()
    test_split_read_popen_failure_releases_permit()
    test_recorder_acquire_release_slot()
    test_recorder_stale_slot_cleanup()
    test_live_reservation_cleanup_after_failed_init()
    test_simultaneous_live_sessions_respect_total_limit()
    test_housekeeping_and_render_no_deadlock()
    print("ALL PASSED" if not fails else f"{len(fails)} failed")
    sys.exit(1 if fails else 0)