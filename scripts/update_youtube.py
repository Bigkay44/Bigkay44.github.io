#!/usr/bin/env python3
"""Scheduled updater (GitHub Actions, every ~5 min): pulls YouTube stats
for the Saud & Shaqran channel into data.json and appends notification
events for anything new since the previous run:
- new comments (with author + text, fetched from the API),
- new likes on any episode,
- +100 views accumulated on any episode (tracked per-episode via views_mark),
- new subscribers, newly published episodes.
X and TikTok sections of data.json are left untouched.
Requires env YOUTUBE_API_KEY (YouTube Data API v3). Stdlib only."""
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

CHANNEL_ID = "UCX_NewOFsyfRNzKz4AgwkuQ"
API = "https://www.googleapis.com/youtube/v3"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
DATA = os.path.join(ROOT, "data.json")
MAX_EVENTS = 60


def get(path, params):
    params = dict(params)
    params["key"] = os.environ["YOUTUBE_API_KEY"]
    url = f"{API}/{path}?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.load(r)


def esc(s):
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace("\n", " ").strip())


def newest_comments(video_id, count):
    """Return up to `count` newest top-level comments as event texts."""
    out = []
    try:
        res = get("commentThreads", {
            "part": "snippet", "videoId": video_id,
            "order": "time", "maxResults": min(max(count, 1), 5),
        })
        for it in res.get("items", []):
            sn = it["snippet"]["topLevelComment"]["snippet"]
            author = esc(sn.get("authorDisplayName", ""))
            if sn.get("authorChannelId", {}).get("value") == CHANNEL_ID:
                continue
            text = esc(sn.get("textDisplay", ""))[:120]
            out.append((author, text))
    except Exception as e:  # comments disabled or API hiccup: count-only event
        print(f"comment fetch failed for {video_id}: {e}", file=sys.stderr)
    return out


def main():
    if not os.environ.get("YOUTUBE_API_KEY"):
        print("YOUTUBE_API_KEY is not set", file=sys.stderr)
        return 1
    with open(DATA, encoding="utf-8") as f:
        data = json.load(f)

    yt = data.setdefault("youtube", {})
    episodes = yt.get("episodes", [])
    old_eps = {e["id"]: dict(e) for e in episodes if e.get("id")}
    old_subs = yt.get("subscribers")
    baseline = not data.get("events_baseline")

    ch = get("channels", {"part": "statistics,contentDetails", "id": CHANNEL_ID})
    items = ch.get("items", [])
    if not items:
        print("Channel not found", file=sys.stderr)
        return 1
    stats = items[0]["statistics"]
    yt["subscribers"] = int(stats.get("subscriberCount", yt.get("subscribers", 0)))

    # Total views: the channel-level viewCount lags Studio badly, so sum the
    # view counts of every public video in the uploads playlist instead.
    uploads = items[0].get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
    if uploads:
        all_ids = []
        token = None
        while True:
            params = {"part": "contentDetails", "playlistId": uploads, "maxResults": 50}
            if token:
                params["pageToken"] = token
            pl = get("playlistItems", params)
            for it in pl.get("items", []):
                vid = it.get("contentDetails", {}).get("videoId")
                if vid:
                    all_ids.append(vid)
            token = pl.get("nextPageToken")
            if not token:
                break
        total = 0
        for i in range(0, len(all_ids), 50):
            chunk = all_ids[i:i + 50]
            vids = get("videos", {"part": "statistics", "id": ",".join(chunk), "maxResults": 50})
            for v in vids.get("items", []):
                total += int(v.get("statistics", {}).get("viewCount", 0))
        yt["total_views"] = total
    else:
        yt["total_views"] = int(stats.get("viewCount", yt.get("total_views", 0)))

    ids = [e["id"] for e in episodes if e.get("id")]
    if ids:
        vids = get("videos", {"part": "statistics", "id": ",".join(ids), "maxResults": 50})
        by_id = {v["id"]: v.get("statistics", {}) for v in vids.get("items", [])}
        for e in episodes:
            s = by_id.get(e["id"])
            if s:
                e["views"] = int(s.get("viewCount", e["views"]))
                e["likes"] = int(s.get("likeCount", e["likes"]))
                e["comments"] = int(s.get("commentCount", e["comments"]))
    yt["total_likes"] = sum(e.get("likes", 0) for e in episodes)
    yt["total_comments"] = sum(e.get("comments", 0) for e in episodes)

    now = datetime.now(ZoneInfo("Asia/Riyadh")).isoformat(timespec="seconds")
    new_events = []

    if baseline:
        # First run of the events engine: set checkpoints silently.
        for e in episodes:
            e["views_mark"] = e.get("views", 0)
        data["events_baseline"] = True
        data.setdefault("events", [])
    else:
        if old_subs is not None and yt["subscribers"] > old_subs:
            d = yt["subscribers"] - old_subs
            txt = ("🎉 مشترك جديد! صار عدد المشتركين <b>%d</b>" % yt["subscribers"]) if d == 1 \
                else ("🎉 +%d مشتركين جدد! صار العدد <b>%d</b>" % (d, yt["subscribers"]))
            new_events.append({"t": now, "kind": "subs", "text": txt})
        for e in episodes:
            old = old_eps.get(e["id"])
            if old is None:
                continue
            city = esc(e.get("city", ""))
            # newly published (was scheduled/unlisted at 0, now has views)
            if old.get("views", 0) == 0 and e.get("views", 0) > 0:
                new_events.append({"t": now, "kind": "publish",
                                   "text": "🚀 نُشرت حلقة <b>%s</b> وبدأت تجمع المشاهدات." % city})
                e["views_mark"] = e["views"]
            # +100 views accumulated since last notified checkpoint
            mark = e.get("views_mark", old.get("views", 0))
            gained = e.get("views", 0) - mark
            if gained >= 100:
                new_events.append({"t": now, "kind": "views",
                                   "text": "📈 حلقة <b>%s</b> زادت <b>%d مشاهدة</b> — وصلت %d."
                                           % (city, gained, e["views"])})
                e["views_mark"] = e["views"]
            elif "views_mark" not in e:
                e["views_mark"] = mark
            # new likes
            dl = e.get("likes", 0) - old.get("likes", 0)
            if dl == 1:
                new_events.append({"t": now, "kind": "like",
                                   "text": "❤️ إعجاب جديد على حلقة <b>%s</b>." % city})
            elif dl > 1:
                new_events.append({"t": now, "kind": "like",
                                   "text": "❤️ +%d إعجاب جديد على حلقة <b>%s</b>." % (dl, city)})
            # new comments (with text when fetchable)
            dc = e.get("comments", 0) - old.get("comments", 0)
            if dc > 0:
                found = newest_comments(e["id"], dc)
                if found:
                    for author, text in found[:dc]:
                        new_events.append({"t": now, "kind": "comment",
                                           "text": "💬 تعليق جديد من <b>%s</b> على حلقة <b>%s</b>: «%s»"
                                                   % (author, city, text)})
                else:
                    new_events.append({"t": now, "kind": "comment",
                                       "text": "💬 %d تعليق جديد على حلقة <b>%s</b>." % (dc, city)})

    if new_events:
        data["events"] = (new_events + data.get("events", []))[:MAX_EVENTS]

    data["updated_at"] = now
    data["source"] = "GitHub Actions — YouTube API"
    with open(DATA, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print("data.json updated:", now, "| new events:", len(new_events))
    return 0


if __name__ == "__main__":
    sys.exit(main())
