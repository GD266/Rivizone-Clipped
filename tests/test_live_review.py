"""Buffered quality review of live recordings: off by default; when on, whole batches are judged with pictures and
words, a clip needs two approvals, and nothing else (loudness, phrases, a forced clip) makes one."""
import io
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

temp = Path(tempfile.mkdtemp(prefix="pc-review-"))
os.environ.update(PEAKCUT_DATA=str(temp / "data"), DATABASE_URL="", PEAKCUT_ACCOUNTS="0", PEAKCUT_FETCH_MODEL="0",
                  PEAKCUT_UPDATE_CHECK="0")
sys.path.insert(0, ".")
from PIL import Image   # noqa: E402
from studio import ai, auth, brain, config, creators, ctx, db, jobs, live, review   # noqa: E402

fails = []


def check(name, ok, extra=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   {extra}"))
    if not ok:
        fails.append(name)


db.init()
with ctx.as_user(auth.local_user().id):
    check("the review is off by default", creators.DEFAULTS["live_review"] is False)
    check("the batch length stays within 10 to 15 minutes",
          creators._clean({"live_review_min": 1})["live_review_min"] == 10
          and creators._clean({"live_review_min": 90})["live_review_min"] == 15)
    cr = creators.create({"name": "Review", "live_review": True, "min_len": 30, "max_len": 60, "min_score": 80,
                          "live_per_hour": 2, "trigger_words": "clip that", "live_review_focus": "boss fights"})
    check("the settings are saved", cr["live_review"] is True and cr["live_review_focus"] == "boss fights")

    def session(**settings):
        job = jobs.create({"type": "file", "name": "Live", "url": ""}, {}, enqueue=False, creator=cr["id"], kind="live")
        job.update(title="A stream", uploader="Someone", ai={})
        s = live.Session(job, creators.get(cr["id"]))
        s.settings.update(settings)
        return s

    # ---------------- when a batch is due
    asked = []
    s = session()
    s._ask_ai = lambda window=None, why=None: asked.append(window)
    s.t_done = s.seg_clock = 599
    s._review_step()
    check("nothing is reviewed before a whole batch", not asked)
    s.t_done = s.seg_clock = 600
    s._review_step()
    check("the first batch is the first ten minutes", asked[-1:] == [(0.0, 600)], asked)
    s._review_done(600)
    s.t_done = s.seg_clock = 1200
    s._review_step()
    check("the next batch starts a minute early", asked[-1] == (540, 1200), asked)
    n = len(asked)
    s.ai_busy = 1.0
    s._review_step()
    check("one review at a time", len(asked) == n)
    s.ai_busy, s.t_done, s.seg_clock = 0.0, 1200, 1150
    s._review_step()
    check("the review waits for the picture to catch up with the sound", len(asked) == n)
    s._review_done(1200)
    s.ended, s.t_done = True, 1300
    s._review_step()
    check("when the stream ends, what is left is reviewed", asked[-1] == (1140, 1300), asked)
    n = len(asked)
    s.user_stopped = True
    s._review_step()
    check("Stop starts no further review", len(asked) == n)

    s = session()
    s.spike, s.said = {"t": 5, "why": "x"}, {"t": 5, "why": "x"}
    s._triggers([{"w": "clip", "s": 50, "e": 51}, {"w": "that", "s": 51, "e": 52}])
    s._review_step()
    check("jumps, 'clip it' and your phrases start nothing", not s.manual and s.spike is None and s.said is None)

    # ---------------- footage is held until it is reviewed
    s = session(buffer_min=5)
    s.seg_clock = 1000.0
    check("footage not reviewed yet is kept past the buffer length", s._keep_from() <= -60, s._keep_from())
    s.seg_clock = 10000.0
    check("but not for ever", s._keep_from() == 10000 - 300 - 1200, s._keep_from())
    s.settings["live_review"] = False
    check("with the review off the buffer is trimmed as before", s._keep_from() == 10000 - 300, s._keep_from())

    # ---------------- judging
    good = {"start": 120, "end": 165, "score": 92, "hook": "What a save", "title": "A surprising save", "reason": "payoff"}

    def answers(value):
        brain.ask_ai = lambda *a, **k: (value, "m", 7)

    real_ask = brain.ask_ai

    def first_look(value):
        answers(value)
        return brain.review_buffer([], 0, 600, [b"j"], "t", "u", 30, 60, 80)[0]

    check("a strong moment of the right length is picked", (first_look([good]) or {}).get("end") == 165)
    for name, change in (("a weak moment", {"score": 79}), ("a moment past the batch", {"end": 640}),
                         ("too long a moment", {"end": 200}), ("too short a moment", {"end": 130}),
                         ("a time that is not a number", {"start": "nan"}), ("a moment without a heading", {"hook": ""})):
        check(name + " is left out", first_look([dict(good, **change)]) is None)
    check("an empty answer picks nothing", first_look([]) is None)
    for name, value in (("'true' as text", [{"approved": "true", "score": 99}]),
                        ("a low score", [{"approved": True, "score": 50}]), ("no answer", [])):
        answers(value)
        check(f"the close check refuses {name}", brain.check_buffer_clip([], good, [b"j"], min_score=80)[0]["approved"] is False)
    sent = []
    brain.ask_ai = lambda prompt, *a, **k: (sent.append((prompt, k)), ([], "m", 1))[1]
    brain.review_buffer([], 0, 600, [b"one", b"two"], focus=("boss fights " * 30, "campaign wish"),
                        taken=[{"start": 100, "end": 130}])
    check("the pictures and what to look for reach the AI",
          len(sent[0][1]["images"]) == 2 and "boss fights" in sent[0][0])
    check("a long wish does not push out the campaign's", "campaign wish" in sent[0][0])
    check("the AI is told what is already clipped", "100 to 130" in sent[0][0])
    answers([dict(good, score=99), dict(good, start=300, end=345)])
    got = brain.review_buffer([], 0, 600, [b"j"], min_len=30, usable=lambda s, e: s > 200)[0]
    check("when the best moment is taken, the next one is picked", got and got["start"] == 300, got)
    brain.ask_ai = real_ask

    # ---------------- a whole review
    real = (review.sheets, brain.review_buffer, brain.check_buffer_clip)
    review.sheets = lambda *a, **k: [b"j"]
    tidy = brain._tidy(good, 120, 165)

    config.ai_ready = lambda: True

    def run(pick, verdict=None, error=None, prepare=None):
        s = session()
        s.seg_clock, made = 600.0, []
        s._add_clip = made.append
        if prepare:
            prepare(s)

        def look(*a, **k):
            if error:
                raise error
            return (dict(pick) if pick else None), 1
        brain.review_buffer = look
        brain.check_buffer_clip = lambda *a, **k: (verdict or {"approved": True, "score": 88, "reason": "ok"}, 1)
        s._review_check(0, 600)
        return s, made

    s, made = run(tidy)
    check("two approvals make one clip, with the lower score", len(made) == 1 and made[0]["score"] == 88
          and made[0]["reviewed"] and s.review_end == 600)
    s, made = run(None)
    check("no moment, no clip, and the batch is done", not made and s.review_end == 600)
    _, made = run(tidy, {"approved": False, "score": 20, "reason": "an ad"})
    check("a no from the close check means no clip", not made)
    s, made = run(tidy, error=RuntimeError("AI unavailable"))
    check("a failed review makes no clip and is tried again",
          not made and s.review_end == 0 and s.review_tries == 1 and s.review_after > 0)
    s._review_check(0, 600)
    s._review_check(0, 600)
    check("after three failures the batch is let go", s.review_end == 600 and s.review_tries == 0)
    s, _ = run(tidy, error=RuntimeError("x"), prepare=lambda s: setattr(s, "ended", True))
    check("at the end of a stream a failed batch is not waited for", s.review_end == 600)
    _, made = run(tidy, prepare=lambda s: s.job.update(clips=[dict(tidy, status="done")]))
    check("a moment already clipped is not clipped again", not made)
    two = [dict(tidy, start=900, end=930, reviewed=True, status="done", made_at=live.time.time())] * 2
    _, made = run(tidy, prepare=lambda s: s.job.update(clips=list(two)))
    check("the clips-per-hour limit holds", not made)
    _, made = run(tidy, prepare=lambda s: setattr(s, "user_stopped", True))
    check("nothing is added after Stop", not made)

    # a batch that failed just before the stream ended is still looked at before the recording is wrapped up
    s = session()
    s.t_done, s.seg_clock, s.ended, s.review_after = 700, 700, True, live.time.time() + 999
    tried = []
    s._ask_ai = lambda window=None, why=None: tried.append(window)
    s._review_step()
    check("a batch waiting to be retried is tried at once when the stream ends", tried == [(0.0, 600)] and s._review_left(), tried)

    # ---------------- retries, busy, Stop and switching off
    def counted(close_errors):
        s = session()
        s.seg_clock, calls, made = 600.0, [], []
        s._add_clip = made.append
        brain.review_buffer = lambda *a, **k: (calls.append("first"), (dict(tidy), 1))[1]

        def close(*a, **k):
            calls.append("close")
            if close_errors:
                raise close_errors.pop(0)
            return {"approved": True, "score": 90, "reason": "ok"}, 1
        brain.check_buffer_clip = close
        return s, calls, made

    s, calls, made = counted([RuntimeError("503")])
    s._review_check(0, 600)
    s._review_check(0, 600)
    check("a failed close check is retried without paying for the first look again",
          calls == ["first", "close", "close"] and len(made) == 1, calls)
    s, calls, made = counted([ai.Busy("busy")] * 5)
    for _ in range(5):
        s._review_check(0, 600)
    check("a busy AI on this machine does not use up the tries", s.review_end == 0 and s.review_tries == 0)
    s._review_check(0, 600)
    check("and the batch is clipped once there is room", len(made) == 1 and s.review_end == 600)

    s, calls, made = counted([])
    brain.review_buffer = lambda *a, **k: (setattr(s, "user_stopped", True), (dict(tidy), 1))[1]
    s._review_check(0, 600)
    check("Stop during the first look means no close check and no clip", "close" not in calls and not made)
    s, calls, made = counted([])
    s.review_end = 1300

    def toggled(*a, **k):
        s.review_gen += 1
        return dict(tidy), 1
    brain.review_buffer = toggled
    s._review_check(0, 600)
    check("a check from before the review was switched off is thrown away", not made and s.review_end == 1300)
    s._review_done(600)
    check("reviewed time never goes backwards", s.review_end == 1300)

    s, calls, made = counted([])
    held = []
    s._add_clip = lambda c: held.append(s.review_end)
    s._review_check(0, 600)
    check("the clip is queued before its batch's footage is let go", held == [0.0] and s.review_end == 600, held)

    s = session(max_len=180)
    asked = []
    s._ask_ai = lambda window=None, why=None: asked.append(window)
    s.review_end, s.t_done, s.seg_clock = 600, 1200, 1200
    s._review_step()
    check("long clips get a longer overlap", asked == [(420, 1200)], asked)
    s.ended, s.t_done, asked[:] = True, 700, []
    s._review_step(busy=True)
    s.pending = bytearray(live.SR * 10)
    s._review_step()
    check("the last batch waits for all the speech to be written", not asked)

    s = session(buffer_min=1, max_len=60)
    old = temp / "locked.ts"
    old.write_bytes(b"x")
    s.segments, s.seg_clock, s.review_end = [(old, 0.0, 6.0)], 900.0, 900.0
    real_unlink = Path.unlink

    def locked(self, *a, **k):
        if self.name == "locked.ts":
            raise PermissionError("in use")
        return real_unlink(self, *a, **k)
    Path.unlink = locked
    s._scan_segments()
    Path.unlink = real_unlink
    check("a piece being read is kept for a later pass", len(s.segments) == 1 and old.exists())
    other = temp / "free.ts"
    other.write_bytes(b"x")
    s.segments, s.seg_clock = [(old, 0.0, 6.0), (other, 6.0, 12.0)], 900.0
    Path.unlink = locked
    s._scan_segments()
    Path.unlink = real_unlink
    check("and it does not stop the others being trimmed", [p[0] for p in s.segments] == [old] and not other.exists())
    s.settings["live_review"] = False
    s.segments = [(old, 0.0, 6.0)]
    Path.unlink = locked
    try:
        s._scan_segments()
        raised = False
    except PermissionError:
        raised = True
    Path.unlink = real_unlink
    check("with the review off, trimming behaves exactly as before", raised and not s.segments)

    s, calls, made = counted([ai.Busy("busy")] * 3)
    drawn = []
    review.sheets = lambda *a, **k: (drawn.append(a[1:3]), [b"j"])[1]
    for _ in range(4):
        s._review_check(0, 600)
    check("pictures are made once however often a batch waits", len(drawn) == 2 and len(made) == 1, drawn)
    review.sheets = lambda *a, **k: [b"j"]

    s, calls, made = counted([])
    brain.check_buffer_clip = lambda *a, **k: (calls.append("close"), ({"approved": False, "score": 1, "reason": "no"}, 1))[1]
    s._review_check(0, 600)
    s._review_check(540, 1200)
    check("a moment turned down is not checked a second time", calls.count("close") == 1, calls)

    s = session()
    s.review_end = 600
    s._save_state()
    check("where the review had got to is saved for a restart", s.job["live_state"]["review_end"] == 600)

    # ---------------- real pictures with real ffmpeg
    review.sheets, brain.review_buffer, brain.check_buffer_clip = real
    pieces = []
    for i, (size, rate) in enumerate((("320x180", 10), ("640x360", 20))):
        f = temp / f"p01_{i:05d}.ts"
        subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i",
                        f"testsrc2=size={size}:rate={rate}:duration=6", "-c:v", "libx264", "-preset", "ultrafast",
                        "-f", "mpegts", str(f)], check=True)
        pieces.append((f, i * 6.0, (i + 1) * 6.0))
    got = review.sheets(pieces, 0, 12, 2)
    img = Image.open(io.BytesIO(got[0]))
    check("frames are read across a change of size", len(got) == 1 and img.size == (1280, 408), img.size)
    got = review.sheets(pieces, 0, 12, 0.5)
    check("many frames go on several sheets", len(got) == 2, len(got))
    got = review.sheets(pieces, 5.98, 12, 6, need=1.0)
    check("a time at the very end of a piece still gives a picture", len(got) == 1)
    got = review.sheets(pieces, 100, 112, 2, shift=100)
    check("the difference between the sound and picture clocks is allowed for", len(got) == 1)
    try:
        review.sheets(pieces, 0, 60, 2)
        check("missing footage fails the review", False)
    except ValueError:
        check("missing footage fails the review", True)

print("ALL PASSED" if not fails else f"{len(fails)} FAILED")
sys.exit(1 if fails else 0)
