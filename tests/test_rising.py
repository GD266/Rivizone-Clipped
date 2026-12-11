"""Rising now: a streamer's newest YouTube videos, fastest-growing first. Shorts and old videos are left out, a video
already clipped says so, one channel YouTube won't answer for leaves the others shown, and each person only sees
their own streamers. YouTube is replaced by a stand-in, so nothing leaves this machine."""
import os, sys, tempfile, time
os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-rising-")
os.environ.update(DATABASE_URL="", PEAKCUT_VERIFY_EMAIL="0")
sys.path.insert(0, ".")
from datetime import datetime, timezone   # noqa: E402
from fastapi.testclient import TestClient   # noqa: E402
from studio import auth, creators, ctx, db, profiles, rising, server   # noqa: E402
db.init()
fails = []


def check(n, got, want=True):
    ok = want(got) if callable(want) else got == want
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"   got {got!r}")); ok or fails.append(n)


NOW = time.time()
A, B = "UC" + "a" * 22, "UC" + "b" * 22


def entry(vid, hours_ago, views, short=False):
    when = datetime.fromtimestamp(NOW - hours_ago * 3600, timezone.utc).isoformat()
    link = f"https://www.youtube.com/{'shorts/' + vid if short else 'watch?v=' + vid}"
    return f"""<entry><yt:videoId>{vid}</yt:videoId><title>Video {vid}</title><link rel="alternate" href="{link}"/>
      <published>{when}</published><media:group><media:community><media:statistics views="{views}"/></media:community></media:group></entry>"""


def feed(*entries):
    return ("""<?xml version="1.0" encoding="UTF-8"?><feed xmlns:yt="http://www.youtube.com/xml/schemas/2015"
      xmlns:media="http://search.yahoo.com/mrss/" xmlns="http://www.w3.org/2005/Atom">""" + "".join(entries) + "</feed>").encode()


FEEDS = {A: feed(entry("newfast0001", 10, 50_000), entry("shortclip01", 5, 900_000, short=True),
                 entry("normal00001", 72, 7_200), entry("normal00002", 120, 15_000), entry("oldvideo001", 24 * 30, 2_000_000)),
         B: feed(entry("bbbbbbbbbb1", 48, 4_800))}
asked = []


def fake_get(url, accept="text/html", limit=0):
    asked.append(url)
    if url.startswith(rising.FEED):
        cid = url[len(rising.FEED):]
        if cid not in FEEDS:
            raise OSError("YouTube said no")
        return "application/atom+xml", FEEDS[cid]
    if url == "https://www.youtube.com/@handlechannel":
        return "text/html", f'<html><link rel="canonical" href="https://www.youtube.com/channel/{B}"></html>'.encode()
    raise OSError("offline in tests")


profiles._get = fake_get
profiles.refresh = lambda *a, **k: None
profiles.needs_refresh = lambda c: False

check("a /channel/ link needs no lookup", (rising.channel_id(f"https://www.youtube.com/channel/{A}"), asked), (A, []))
check("an @handle is looked up once from its page", rising.channel_id("https://www.youtube.com/@handlechannel"), B)
rising.channel_id("https://www.youtube.com/@handlechannel")
check("...and remembered", len(asked), 1)

vs = rising.parse(FEEDS[A], NOW)
check("shorts are left out (they are clips already)", "shortclip01" not in [v["id"] for v in vs])
check("pace is views per hour since it went up", [v["per_hour"] for v in vs if v["id"] == "newfast0001"], [5000.0])
check("a video less than an hour old counts as one hour", rising.parse(feed(entry("brandnew001", 0.1, 300)), NOW)[0]["per_hour"], 300.0)

BASE = "https://clips.example.com"
u, _ = auth._create("fan@example.com", "fan", password_hash="x")
cl = TestClient(server.app, base_url=BASE, follow_redirects=False)
cl.cookies.set(auth.COOKIE, auth.start_session(u.id))
H = {"Origin": BASE}
with ctx.as_user(u.id):
    creators.create({"name": "Alpha", "channel": f"https://www.youtube.com/channel/{A}"})
    creators.create({"name": "Gone", "channel": "https://www.youtube.com/channel/UC" + "z" * 22})
    creators.create({"name": "Twitchy", "channel": "https://www.twitch.tv/twitchy"})

r = cl.get("/api/rising")
check("the page loads", r.status_code, 200)
out = r.json()
ids = [v["id"] for v in out["videos"]]
check("fastest first; old videos left out", ids, ["newfast0001", "normal00002", "normal00001"])
first = out["videos"][0]
check("well above the channel's usual pace is rising", (first["rising"], first["pace"] >= rising.HOT), (True, True))
check("an ordinary video is not", out["videos"][-1]["rising"], False)
check("each video says whose it is", (first["creator"], first["name"]), ("alpha", "Alpha"))
check("thumbnails come through PeakCut's own address", first["thumb"].startswith("/api/discover/img?u=https%3A%2F%2Fi.ytimg.com"))
check("a channel YouTube won't answer for is named, the rest still shown", out["failed"], ["Gone"])
check("streamers without YouTube are listed as such", out["without"], ["Twitchy"])
check("nothing clipped yet", [v["clipped"] for v in out["videos"]], [False, False, False])

rising.discover._cache.clear()
with ctx.as_user(u.id):
    got = rising.mine({"normal00001"})
check("a video already clipped here says so", [v["id"] for v in got["videos"] if v["clipped"]], ["normal00001"])

n = len(asked)
cl.get("/api/rising")
check("YouTube is asked once per channel every 15 minutes (and not straight away again after it refused), not on every visit", len(asked), n)

other, _ = auth._create("other@example.com", "other", password_hash="x")
oc = TestClient(server.app, base_url=BASE, follow_redirects=False)
oc.cookies.set(auth.COOKIE, auth.start_session(other.id))
check("someone else sees none of your streamers' videos", oc.get("/api/rising").json()["videos"], [])
check("signed out, the page is not there", TestClient(server.app, base_url=BASE).get("/api/rising").status_code in (401, 403))

print("ALL PASSED" if not fails else f"{len(fails)} FAILED")
sys.exit(1 if fails else 0)
