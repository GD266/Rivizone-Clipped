"""Rising now: which of your streamers' newest YouTube videos are gaining views fastest, so you know what to clip first.

Read from each channel's public feed (youtube.com/feeds/videos.xml), free and without a key: it lists the channel's
latest uploads, when each went up and how many views it has. A video's pace is its views per hour since it went up.
It counts as rising when that pace is well above the channel's usual one (the middle pace of its recent videos).
This is a rough guide, not a forecast: a brand-new video always looks fast in its first hours.
Shorts are left out, since they are already clips. Each channel is read at most once every 15 minutes, and every
user who follows the same channel shares that one read."""
import re
import statistics
import time
import xml.etree.ElementTree as ET
from datetime import datetime

from . import creators, discover, profiles

FEED = "https://www.youtube.com/feeds/videos.xml?channel_id="
EVERY = 15 * 60         # seconds a channel's feed is reused
DAYS = 14               # only videos newer than this are shown
HOT = 1.5               # this many times the channel's usual pace counts as rising
MAX_FEED = 2_000_000
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
      "media": "http://search.yahoo.com/mrss/"}
_ids: dict = {}         # channel link -> its channel id, which never changes


def channel_id(url: str) -> str:
    """The UC... id of a YouTube channel link (/channel/UC..., /@handle, /c/name), read from its page if needed."""
    m = re.search(r"/channel/(UC[\w-]{22})", url)
    if m:
        return m.group(1)
    if url not in _ids:
        _, raw = profiles._get(url)
        html = raw.decode("utf-8", "replace")
        m = (re.search(r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{22})"', html)
             or re.search(r'"(?:channelId|externalId)":"(UC[\w-]{22})"', html))
        if not m:
            raise ValueError("YouTube did not say which channel this is")
        _ids[url] = m.group(1)
    return _ids[url]


def parse(xml: bytes, now: float) -> list:
    """The feed's videos (shorts left out), each with its views and its views per hour since it went up."""
    out = []
    for e in ET.fromstring(xml).findall("a:entry", NS):
        vid, link = e.findtext("yt:videoId", "", NS), e.find("a:link", NS)
        if not re.fullmatch(r"[\w-]{11}", vid) or (link is not None and "/shorts/" in (link.get("href") or "")):
            continue
        try:
            went_up = datetime.fromisoformat(e.findtext("a:published", "", NS)).timestamp()
        except ValueError:
            continue
        st = e.find("media:group/media:community/media:statistics", NS)
        views = int((st.get("views") if st is not None else 0) or 0)
        out.append({"id": vid, "url": "https://www.youtube.com/watch?v=" + vid, "title": e.findtext("a:title", "", NS)[:200],
                    "published": went_up, "views": views, "per_hour": round(views / max(1.0, (now - went_up) / 3600), 1)})
    return out


_refused: dict = {}     # channel link -> when YouTube last would not answer for it
RETRY = 5 * 60          # seconds before a channel that failed is asked for again


def channel(url: str) -> list:
    if time.time() - _refused.get(url, 0) < RETRY:
        raise OSError("YouTube did not answer for this channel a moment ago")
    try:
        cid = channel_id(url)
        return discover._shared("rise:" + cid, EVERY, lambda: parse(profiles._get(FEED + cid, "application/atom+xml", MAX_FEED)[1], time.time()))
    except Exception:
        _refused[url] = time.time()
        raise


def mine(clipped=()) -> dict:
    """The newest videos of every streamer of whoever is asking that has a YouTube channel, fastest first.
    `clipped` holds the video ids already made into clips here, so the page can say so."""
    cs = [c for c in creators.all_creators() if (c.get("channels") or {}).get("youtube")]
    reads = {c["id"]: profiles._pool.submit(channel, c["channels"]["youtube"]) for c in cs}
    now, videos, failed = time.time(), [], []
    for c in cs:
        try:
            feed = reads[c["id"]].result(timeout=20)
        except Exception:  # noqa: BLE001 - one channel that can't be read leaves the others shown
            failed.append(c["name"])
            continue
        usual = statistics.median([v["per_hour"] for v in feed]) if feed else 0
        for v in feed:
            if now - v["published"] > DAYS * 86400:
                continue
            pace = round(v["per_hour"] / usual, 1) if usual else 0
            videos.append({**v, "creator": c["id"], "name": c["name"], "pace": pace, "rising": pace >= HOT,
                           "clipped": v["id"] in clipped, "thumb": discover.pic(f"https://i.ytimg.com/vi/{v['id']}/mqdefault.jpg", 640)})
    videos.sort(key=lambda v: -v["per_hour"])
    return {"videos": videos, "channels": len(cs), "failed": failed,
            "without": [c["name"] for c in creators.all_creators() if not (c.get("channels") or {}).get("youtube")]}
