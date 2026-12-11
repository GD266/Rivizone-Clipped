"""A clip's first frame is the moment the clip starts, not a still picture repeated to fill a gap.

After a seek, ffmpeg hands over its first frame still carrying the timestamp it had in the file — a keyframe
can be a second or two before the moment asked for. The fps filter then fills from zero by repeating that
frame, so the clip opens on a frozen picture and comes out longer than it was asked for.
Runs against the code directly, with its own empty data folder."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, ".")
WORK = Path(tempfile.mkdtemp(prefix="pc-clipstart-"))
os.environ.update(PEAKCUT_DATA=str(WORK), DATABASE_URL="", PEAKCUT_ACCOUNTS="0")
from studio import config, render, split  # noqa: E402

fails = []


def check(name, got, want=True):
    ok = want(got) if callable(want) else got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got {got!r}"))
    ok or fails.append(name)


def unrebased(chain):
    """Every part of a filter graph that sets a frame rate without first putting its first frame at zero."""
    bad = []
    for part in chain.split(";"):
        if f"fps={config.OUT_FPS}" in part and "setpts=PTS-STARTPTS" not in part:
            bad.append(part.strip())
    return bad


# ---- every layout starts the clip's clock before it fixes the frame rate
for layout in render.LAYOUTS:
    chain = render._filter(layout, 1080, [0, 0, 300, 170] if layout == "gameplay" else None)
    check(f"{layout} puts the first frame at the start", chain.split(",")[0], "[0:v]setpts=PTS-STARTPTS")
    check(f"{layout} never sets a frame rate before it", unrebased(chain), [])

# ---- the streamer's cam, stacked and cut from the picture
CAM = {"stack": True, "bh": 560, "by": 0, "sw": 300, "sh": 300, "sx": 900, "sy": 40, "bw": 1080, "bx": 0,
       "mask": None, "border": None}
check("a stacked cam never sets a frame rate before starting the clock", unrebased(render.cam_filter(CAM, "gameplay", 1080)), [])
CAM["stack"] = False
check("a cam cut from the picture never does either", unrebased(render.cam_filter(CAM, "gameplay", 1080)), [])

# ---- a clip whose first frame arrives late comes out at exactly the rate asked for
SRC = WORK / "late.mp4"
subprocess.run(["ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "nullsrc=s=320x180:r=30,noise=alls=30:allf=t",
                "-t", "5", "-c:v", "libx264", "-preset", "ultrafast", "-g", "150", "-pix_fmt", "yuv420p",
                str(SRC)], check=True)
WANT = 3 * config.OUT_FPS


def frames(chain):
    raw = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-i", str(SRC), "-t", "3", "-an",
                          "-vf", chain, "-f", "rawvideo", "-"], capture_output=True).stdout or b""
    return len(raw) // (160 * 90)


LATE = "setpts=PTS+1.833/TB"          # the first frame arrives 1.833s into the file's clock, as after a seek
check("without starting the clock the frame count is wrong",
      frames(f"{LATE},fps={config.OUT_FPS},scale=160:90,format=gray"), lambda v: v != WANT)
check("with it, exactly the frames three seconds hold",
      frames(f"{LATE},setpts=PTS-STARTPTS,fps={config.OUT_FPS},scale=160:90,format=gray"), WANT)
check("and a clip that already starts at zero is unchanged",
      frames(f"setpts=PTS-STARTPTS,fps={config.OUT_FPS},scale=160:90,format=gray"), WANT)

# ---- the podcast split: the same two steps, in the graph that draws the layout
PLAN = {"fps": config.OUT_FPS, "frames": 90, "w": 1280, "h": 720,
        "segments": [{"a": 0, "b": 45, "mode": "full", "boxes": [{"x": 0, "y": 0, "w": 1280, "h": 720}]},
                     {"a": 45, "b": 90, "mode": "full", "boxes": [{"x": 0, "y": 0, "w": 1280, "h": 720}]}]}
CHECK_GRAPH = split.graph(PLAN)
check("the podcast split puts the first frame at the start", CHECK_GRAPH.split(",")[0], "[0:v]setpts=PTS-STARTPTS")
check("and never sets a frame rate before it", unrebased(CHECK_GRAPH), [])

# ---- the sound keeps step with the picture through a real seek
# A beep and a flash at the same moment, in a source whose only keyframe is at the start: the cut asks for a
# moment no keyframe sits on, which is where the picture used to come out with a repeated frame at the front.
import array  # noqa: E402
import wave  # noqa: E402

BEAT = 3.30
AV = WORK / "beat.mp4"
subprocess.run(["ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", (f"color=c=0x101010:s=320x180:r=30:d=6,"
                                      f"drawbox=x=0:y=0:w=320:h=180:color=white:t=fill:"
                                      f"enable='eq(n,{round(BEAT * 30)})'"),
                "-f", "lavfi", "-i", (f"aevalsrc='if(between(t,{BEAT},{BEAT}+0.1),0.9*sin(2*PI*1000*t),0)'"
                                      ":s=48000:d=6"),
                "-c:v", "libx264", "-preset", "ultrafast", "-g", "300", "-keyint_min", "300",
                "-sc_threshold", "0", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-shortest",
                str(AV)], check=True)
CUT = WORK / "beat-clip.mp4"
subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{BEAT:.2f}", "-t", "1.5", "-i", str(AV),
                "-filter_complex", render._filter("crop", 1800), "-map", "[v0]", "-map", "0:a:0",
                "-af", render.AUDIO, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "48000", str(CUT)], check=True)


def flash_at(path):
    """When the flash is shown, in seconds into the clip, and how many frames the clip holds."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vf", "scale=64:36,format=gray",
                          "-f", "rawvideo", "-"], capture_output=True).stdout or b""
    n = len(raw) // (64 * 36)
    brightest = [sum(raw[i * 2304:(i + 1) * 2304]) / 2304 for i in range(n)]
    return brightest.index(max(brightest)) / config.OUT_FPS, n


def beep_at(path):
    """When the beep starts, in seconds into the clip."""
    wav = path.with_suffix(".wav")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(path), "-ac", "1", "-ar", "48000", str(wav)],
                   check=True)
    with wave.open(str(wav)) as w:
        data = array.array("h")
        data.frombytes(w.readframes(w.getnframes()))
    loudest = max(abs(x) for x in data) or 1
    return next(i / 48000 for i, x in enumerate(data) if abs(x) > loudest * 0.5)


FLASH, GOT_FRAMES = flash_at(CUT)
BEEP = beep_at(CUT)
check("a flash and a beep at the same moment still line up after the seek", abs(FLASH - BEEP),
      lambda d: d <= 1.0 / config.OUT_FPS + 0.005)
check("and the clip holds exactly the frames its length asks for", GOT_FRAMES, int(1.5 * config.OUT_FPS))

# ---- and when the first frame really is late (only reachable by moving it, not by seeking), the sound
# takes the same step: both streams are put at zero, so the gap the old chain filled with a still picture
# is closed on both sides instead of moving the picture against the sound.
LATE = 1.833
DUR = 2.5                       # long enough to hold the beep even while it is 1.833 s behind the picture


def late_pair(vchain, achain):
    """A flash at picture moment zero and a beep at sound moment zero, both carried 1.833 s late, run through
    the two chains. Returns (frame the flash is on, second the beep starts, number of frames)."""
    raw, pcm = WORK / "late.raw", WORK / "late.pcm"
    vsrc = ("color=c=0x101010:s=320x180:r=30:d=4,"
            "drawbox=x=0:y=0:w=320:h=180:color=white:t=fill:enable='eq(n,0)',"
            f"setpts=PTS+{LATE}/TB")
    asrc = f"aevalsrc='if(between(t,0,0.2),0.9*sin(2*PI*1000*t),0)':s=48000:d=4,asetpts=PTS+{LATE}/TB"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", vsrc, "-f", "lavfi", "-i", asrc,
                    "-filter_complex", f"[0:v]{vchain}[v];[1:a]{achain}[a]",
                    "-map", "[v]", "-t", f"{DUR}", "-f", "rawvideo", "-pix_fmt", "gray", str(raw),
                    "-map", "[a]", "-t", f"{DUR}", "-f", "s16le", "-ar", "48000", "-ac", "1", str(pcm)],
                   check=True)
    data = raw.read_bytes()
    n = len(data) // (160 * 90)
    luma = [sum(data[i * 14400:(i + 1) * 14400]) / 14400 for i in range(n)]
    samples = array.array("h")
    samples.frombytes(pcm.read_bytes())
    loudest = max(abs(x) for x in samples) or 1
    beep = next(i / 48000 for i, x in enumerate(samples) if abs(x) > loudest * 0.5)
    return luma.index(max(luma)) / config.OUT_FPS, beep, n


LATE_CHAIN = f"setpts=PTS-STARTPTS,fps={config.OUT_FPS},scale=160:90,format=gray"
check("the sound is put at the start before it is made loud", render.AUDIO.startswith("asetpts=PTS-STARTPTS,"))
FLASH_LATE, BEEP_LATE, LATE_FRAMES = late_pair(LATE_CHAIN, render.AUDIO)
check("with the sound taking the same step the two stay together", abs(FLASH_LATE - BEEP_LATE),
      lambda d: d <= 1.0 / config.OUT_FPS + 0.005)
check("and the frames are exactly the length asked for", LATE_FRAMES, int(DUR * config.OUT_FPS))

print("ALL PASSED" if not fails else f"{len(fails)} FAILED")
sys.exit(1 if fails else 0)